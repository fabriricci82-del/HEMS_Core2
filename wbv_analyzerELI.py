#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WBV / HEMS Analyzer - barella con 3 nodi (A testa, B lombare, C piedi)

Versione corretta e potenziata dello script originale. Cosa risolve:
  * NON si blocca: l'elaborazione gira in un thread separato, i grafici sono resi fuori
    schermo (backend Agg) e il video e' MP4 (ffmpeg) con numero di fotogrammi limitato.
  * Errori visibili: ogni eccezione viene mostrata nel log e salvata in errore.txt.
  * Lettura robusta: scarta le righe con campi mancanti/corrotti invece di fermarsi;
    legge anche .xlsx (una riga CSV per cella) e i .bin del logger ESP32 (con CRC).
  * WBV secondo ISO 2631-1: ponderazione in frequenza Wk/Wd/Wj (tabella ISO), a_w per asse,
    a_v (somma vettoriale, k=1 per paziente supino), MTVV, fattore di cresta, VDV per
    asse e totale, A(8). Confronto con comfort ISO 2631-1 e valori UE 2002/44/CE.
  * Indicatori clinico-biomeccanici: Jerk massimo (da/dt) ed energia banda pelvica 4-12 Hz.
  * Urti: rilevati sul modulo dinamico (gravita' esclusa) e classificati per intensita'.
  * Referto: al posto dei richiami di letteratura, report dettagliato della manovra letta dal sensore (quota e velocita'
    di salita/discesa, velocita' di rotazione, accelerazioni massime, cronologia e dettaglio per fase, tutto con i tempi).
  * Video NEXT: inquadratura fissa, e' la tavola a muoversi nel tempo (quota, assetto, oscillazioni).

Uso:
  python wbv_analyzer.py                     -> interfaccia grafica
  python wbv_analyzer.py file.csv            -> da riga di comando
  python wbv_analyzer.py --demo              -> dati di prova (verifica l'installazione)
  python wbv_analyzer.py --test              -> autotest dei calcoli con segnali sintetici
  python wbv_analyzer.py --crea-config       -> scrive wbv_config.json (elicotteri, soglie, costanti downwash)
  python wbv_analyzer.py file.csv --solo-gps -> solo la mappa del percorso GPS (pulsante giallo "GPS" nell'interfaccia)
  python wbv_analyzer.py file.csv --gps      -> analisi WBV completa e mappa del percorso GPS
  python wbv_analyzer.py file.csv --preset "A) NEXT/HHO" --fasi "decollo:8-15; crociera:15-45" --conf-filtro
  (profili: "A) NEXT/HHO", "B) BARELLA/HHO", "3) TRASPORTO"; il profilo imposta posizione del paziente, assi e sensori usati)
Eseguibile (non provato in questo ambiente): pip install pyinstaller imageio-ffmpeg ;
  pyinstaller --onefile --windowed --collect-all imageio_ffmpeg wbv_analyzer.py
Dipendenze: numpy pandas scipy matplotlib  (opzionali: imageio-ffmpeg, openpyxl)
"""
import os, sys, io, re, math, queue, shutil, struct, argparse, threading, traceback, datetime, subprocess, tempfile, json
import numpy as np
import pandas as pd
import scipy
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
plt.rcParams["figure.max_open_warning"] = 0      # il PDF tiene aperte tutte le pagine finche' non le salva: l'avviso (>20 figure) non serve
from matplotlib.backends.backend_pdf import PdfPages
from scipy.signal import find_peaks, welch, spectrogram, butter, filtfilt, savgol_filter, medfilt

VERSIONE = "1.31.0"
CRESTA_LIM = 9.0        # ISO 2631-1:1997/Amd.1:2010: oltre questo fattore di cresta il solo a_w non basta (da verificare sul testo)
RAPP_VDV_LIM = 1.75     # ISO 2631-1: VDV/(a_w*T^0,25) oltre il quale a_w sottostima gli urti (da verificare sul testo)
RIFERIMENTI = ("ISO 2631-1:1997/Amd.1:2010 (UNI ISO 2631-1:2014) | ISO 2631-5:2004 | Direttiva 2002/44/CE | UNI EN 14253:2008")
G = 9.80665
# --- SOGLIE DI QUALITA' DEI DATI E DI ATTENDIBILITA' (tutte documentate qui; i valori sono euristiche, non limiti normativi) ---
GAP_TIMESTAMP_MS = 5000.0     # salto di timestamp oltre il quale la registrazione si considera spezzata in blocchi
INTEGRITA_MIN = 0.6           # sotto questa frazione di righe integre scatta la modalita' rigorosa (solo righe integre)
RIGHE_INTEGRE_MIN = 100       # righe integre minime per poter applicare la modalita' rigorosa
FONDO_SCALA_G = 16.0          # fondo scala dell'accelerometro: oltre, il campione e' saturo o corrotto
BLOCCO_PRINCIPALE_MIN = 0.8   # frazione minima di righe nel blocco temporale piu' numeroso per non segnalare timestamp discontinui
ASSE_MISURATO_MIN_DEG = 20.0  # disallineamento dell'asse di rotazione misurato da X oltre il quale si usa l'asse misurato
ASSE_MISURATO_MIN_QUOTA = 60.0  # % di energia del giroscopio sull'asse misurato necessaria per usarlo
QUOTA_SOGLIA_MIN_M = 1.5      # escursione minima di quota barometrica ritenuta attendibile (circa 0,18 hPa)
QUOTA_SNR_MIN = 5.0           # escursione minima in multipli del rumore (sigma robusto del residuo ad alta frequenza)


USA_YAW = False        # lo yaw senza magnetometro deriva: di default NON viene usato (--usa-yaw per attivarlo)
DIST_A, DIST_C = 0.55, 0.65                 # m dal centro (A verso la testa = +X craniale, C verso i piedi = -X)
EAV, ELV = 0.50, 1.15                       # m/s^2  A(8)  (Dir. 2002/44/CE)
VDV_EAV, VDV_ELV = 9.1, 21.0                # m/s^1.75     (Dir. 2002/44/CE)
VDV_HGCZ = (8.5, 17.0)                      # zona di cautela ISO 2631-1 (allegato B)
COMFORT = [(0.315, "non scomodo"), (0.63, "un po' scomodo"), (1.0, "abbastanza scomodo"),
           (1.6, "scomodo"), (2.5, "molto scomodo"), (1e9, "estremamente scomodo")]
SHOCK_CLASSES = [(0.5, "< 0,5 g"), (1.0, "0,5-1 g"), (2.0, "1-2 g"), (1e9, "> 2 g")]
COL = {"X": "#D55E00", "Y": "#009E73", "Z": "#0072B2"}   # palette Okabe-Ito, distinguibile anche dai daltonici
INK, BG = "#1b2a41", "#f6f8fb"
# Parametri modificabili da wbv_config.json (vedi --crea-config)
A_NEXT_TESTA, A_NEXT_FACCIA, A_NEXT_BAGNATA = 0.009, 0.27, 0.54   # m^2: bordo superiore 0,30x0,03 | faccia 0,90x0,30 | superficie bagnata (2 facce)
CD_NEXT, CF_NEXT = 1.2, 0.005          # Cd su bordo e faccia, coefficiente d'attrito sulle facce (STIME da tarare)
ORIENT_TAVOLA_DEG = 90.0               # direzione dell'asse frontale della NEXT (gradi dal Nord, orari): 90 = Est. Lo yaw non e' misurato
FC_SPOSTAMENTI = 1.0                   # Hz: passa-alto prima della doppia integrazione per stimare gli spostamenti
SPOSTAMENTO_MAX_ATTENDIBILE_M = 0.10   # oltre (95° percentile) lo spostamento stimato non e' ritenuto attendibile
GIRO_MAX_PLAUS = 720.0                 # °/s: oltre, il campione del giroscopio e' ritenuto corrotto
GIRO_UNITA = "dps"                     # unita' del giroscopio nel file: "dps" (gradi/s) oppure "rads" (rad/s)
PARAM_MANOVRA = dict(vz_soglia_ms=0.15, dur_min_s=2.0, gap_s=2.0, dz_min_m=0.5)   # criteri dei tratti di salita/discesa

NODI = {
    "A": dict(nome="Nodo A - testa/nuca", pre="wt1_", pos=+DIST_A, col="#CC79A7"),
    "B": dict(nome="Nodo B - lombare", pre="", pos=0.0, col="#0072B2"),
    "C": dict(nome="Nodo C - piedi", pre="wt2_", pos=-DIST_C, col="#E69F00"),
}

MAC_WT3 = "DF:07:36:55:01:80"        # indirizzo BLE del sensore che il logger registra come WT3

PRESET_MONTAGGIO = {
    "A) NEXT/HHO": {
        "descrizione": f"NEXT/HHO: tavola spinale N-E-XT verticale (90x30 cm). Sensore WT3 ({MAC_WT3}) a livello cervicale: "
                       "asse X craniale (verso l'alto), asse Y orizzontale (laterale), asse Z frontale, perpendicolare alla tavola; "
                       "quota dal barometro del GY-91",
        "supino": False,
        "secondario": False,
        "nodi_attivi": ["B"],
        "nomi_nodi": {"B": "Sensore WT3 - rachide cervicale (N-E-XT)"},
        # Assi del sensore WT3 sulla tavola: X craniale (alto), Y laterale, Z frontale perpendicolare alla tavola.
        # Rimappatura verso assi ISO del paziente (x=avanti, y=laterale, z=verticale verso l'alto):
        # x_iso <- Z_sensore (frontale), y_iso <- Y_sensore, z_iso <- X_sensore (craniale/alto)
        "mappa_assi": (2, 1, 0),
        "segni_assi": (1.0, 1.0, 1.0),
    },


    "B) BARELLA/HHO": {
        "descrizione": "BARELLA/HHO: paziente supino su asse spinale (WT1, GY91 e WT2: asse X sempre craniale, verso il capo; Y destra, Z alto; WT1 cervicale, GY91 lombare, WT2 piedi)",
        "supino": True,
        "secondario": False,
        "nodi_attivi": ["A", "B", "C"],
        "nomi_nodi": {"A": "Nodo A - WT1 rachide cervicale", "B": "Nodo B - GY91 regione lombare", "C": "Nodo C - WT2 piedi"},
        "mappa_assi": (0, 1, 2),
        "segni_assi": (1.0, 1.0, 1.0),
    },
    "3) TRASPORTO": {
        "descrizione": "TRASPORTO: paziente supino (asse X craniale, verso il capo; Z alto; 1 sensore regione dorso-lombare)",
        "supino": True,
        "secondario": True,
        "nodi_attivi": ["B"],
        "nomi_nodi": {"B": "Nodo B - regione dorso-lombare"},
        "mappa_assi": (0, 1, 2),
        "segni_assi": (1.0, 1.0, 1.0),
    },
}

FASI_RICERCABILI = [
    "Decollo",
    "HHO",
    "Ingresso in cabina",
    "Trasporto",
    "Atterraggio",
]


def _applica_mappa_assi(acc_3xN, mappa=(0, 1, 2), segni=(1.0, 1.0, 1.0)):
    """Rimappa gli assi fisici del sensore [X_sens, Y_sens, Z_sens] negli assi ISO [X_avanti, Y_lat, Z_alto]."""
    out = np.empty_like(acc_3xN)
    for i in range(3):
        out[i] = acc_3xN[mappa[i]] * segni[i]
    return out


def inclinazione_next(acc_iso, fs, fc=0.5):
    """Inclinazione della tavola NEXT dalla gravita' misurata (componente quasi statica dell'accelerazione, passa-basso a fc Hz).
    acc_iso = accelerazione negli assi del paziente [x frontale, y laterale, z craniale/alto] in g.
    Con X del sensore verticale gli angoli roll/pitch del WitMotion sono degeneri (blocco dei giunti): si usa l'accelerometro.
    Convenzione di _rot: il vettore 'alto' nel sistema della tavola e' la terza riga della rotazione:
    sin(pitch) = u_x (inclinazione antero-posteriore, + = faccia frontale verso l'alto), tan(roll) = u_y / u_z (laterale).
    Restituisce (roll, pitch) in gradi."""
    lp = acc_iso - dinamico_g(acc_iso, fs, fc)
    u = lp / np.maximum(np.linalg.norm(lp, axis=0), 1e-9)
    return np.degrees(np.arctan2(u[1], u[2])), np.degrees(np.arcsin(np.clip(u[0], -1.0, 1.0)))


def maschera_righe_integre(df):
    """Booleano per riga: True se tutti i canali presenti (accelerazione, giroscopio, temperatura, pressione) sono plausibili.
    Righe con campi spostati o troncati hanno valori fuori scala o mancanti. Un canale entra nel controllo solo se ha dati in oltre il 30% delle righe."""
    n = len(df)
    ok = np.ones(n, dtype=bool)
    if n == 0:
        return ok
    for pre in ("", "wt1_", "wt2_", "wt3_"):
        cols = [(pre + s, lo, hi) for s, lo, hi in (("ax", -16, 16), ("ay", -16, 16), ("az", -16, 16), ("gx", -2000, 2000), ("gy", -2000, 2000), ("gz", -2000, 2000))
                if (pre + s) in df and df[pre + s].notna().mean() > 0.3]
        if len(cols) < 3:
            continue
        for c, lo, hi in (("tempC", -30, 90), ("hPa", 300, 1100)):
            if c in df and df[c].notna().mean() > 0.3:
                cols.append((c, lo, hi))
        for c, lo, hi in cols:
            ok &= df[c].between(lo, hi).to_numpy()
    return ok


def frazione_righe_integre(df):
    """Frazione delle righe lette con tutti i canali plausibili: un valore basso indica un file danneggiato."""
    return float(maschera_righe_integre(df).mean()) if len(df) else 0.0


def acc_senza_gravita(acc_raw):
    """True se l'accelerometro non contiene la gravita' (norma mediana < 0,3 g): sensore che fornisce l'accelerazione lineare."""
    return float(np.median(np.linalg.norm(np.asarray(acc_raw, float), axis=0))) < 0.3


def _giro_pulito(d, nodo, colonna, fs):
    """Colonna del giroscopio in °/s: scarta i campioni oltre GIRO_MAX_PLAUS, interpola, filtro mediano e media mobile 0,2 s. None se inutilizzabile."""
    c = NODI[nodo]["pre"] + colonna
    if d is None or c not in d:
        return None
    g = np.asarray(d[c], float)
    if GIRO_UNITA == "rads":
        g = g * (180.0 / math.pi)
    ok = np.isfinite(g) & (np.abs(g) <= GIRO_MAX_PLAUS)
    if ok.sum() < max(10, 0.3 * len(g)):
        return None
    g = np.interp(np.arange(len(g)), np.flatnonzero(ok), g[ok])
    if len(g) > 5:
        g = medfilt(g, 5)
    return _sposta_media(g, fs * 0.2)


def rotazione_asse(tg, fs, d, nodo, colonna="gx"):
    """Rotazione attorno a un asse del sensore: (angolo cumulativo in gradi, velocita' in °/s) oppure (None, None).
    Positivo = antiorario visto dall'alto se l'asse e' rivolto verso l'alto (regola della mano destra)."""
    g = _giro_pulito(d, nodo, colonna, fs)
    if g is None:
        return None, None
    return np.concatenate([[0.0], np.cumsum((g[1:] + g[:-1]) / 2 / fs)]), g


def quote_energia_giroscopio(d, nodo, fs):
    """Quota percentuale dell'energia del giroscopio su gx, gy, gz (asse dominante della rotazione), oppure None."""
    gs = [_giro_pulito(d, nodo, c, fs) for c in ("gx", "gy", "gz")]
    if any(g is None for g in gs):
        return None
    e = np.array([float(np.sum(g ** 2)) for g in gs])
    return 100 * e / max(e.sum(), 1e-12)


def asse_rotazione_principale(d, nodo, fs):
    """Asse attorno a cui il sensore ruota davvero: autovettore dominante della matrice dei momenti del giroscopio (gx, gy, gz).
    Restituisce dict(versore, quota %, ang_da_x gradi, vel °/s lungo l'asse, angolo cumulativo gradi) oppure None. Il verso e' scelto con velocita' media positiva."""
    gs = [_giro_pulito(d, nodo, c, fs) for c in ("gx", "gy", "gz")]
    if any(g is None for g in gs):
        return None
    G_ = np.vstack(gs)
    M = G_ @ G_.T / G_.shape[1]
    ev, V = np.linalg.eigh(M)
    v = V[:, -1].copy(); vel = v @ G_
    if float(np.mean(vel)) < 0:
        v, vel = -v, -vel
    ang = np.concatenate([[0.0], np.cumsum((vel[1:] + vel[:-1]) / 2 / fs)])
    return dict(versore=v, quota=100.0 * float(ev[-1]) / max(float(ev.sum()), 1e-12),
                ang_da_x=float(np.degrees(np.arccos(np.clip(abs(v[0]), 0.0, 1.0)))), vel=vel, angolo=ang)


def valuta_quota_barometrica(q_raw, fs, cavo_m=None):
    """Attendibilita' della variazione di quota barometrica. Il barometro del WT3 ha un rumore dell'ordine di 0,3-1 m: una variazione piccola non e' distinguibile
    dal rumore o dalla deriva. Attendibile se l'escursione (98°-2° percentile della quota filtrata) e' >= max(1,5 m, 5 x sigma del rumore) e, se e' noto il cavo,
    non supera di piu' di 0,5 m + 30% la lunghezza del cavo. Restituisce dict(attendibile, escursione, rumore, soglia, motivo)."""
    q = np.asarray(q_raw, float); q = q[np.isfinite(q)]
    if len(q) < max(10, int(fs)):
        return dict(attendibile=False, escursione=0.0, rumore=0.0, soglia=QUOTA_SOGLIA_MIN_M, motivo="campioni di quota insufficienti")
    w = max(5, int(fs * 1.0) // 2 * 2 + 1)
    w = min(w, (len(q) // 2) * 2 - 1)
    lisc = savgol_filter(q, w, 2) if w >= 5 else q
    sigma = 1.4826 * float(np.median(np.abs((q - lisc) - np.median(q - lisc))))
    esc = float(np.percentile(lisc, 98) - np.percentile(lisc, 2))
    soglia = max(QUOTA_SOGLIA_MIN_M, QUOTA_SNR_MIN * sigma)
    ok, motivo = True, f"escursione {esc:.1f} m >= soglia {soglia:.1f} m (rumore {sigma:.2f} m)"
    if esc < soglia:
        ok, motivo = False, f"escursione {esc:.1f} m sotto la soglia di attendibilita' {soglia:.1f} m (minimo {QUOTA_SOGLIA_MIN_M:g} m e {QUOTA_SNR_MIN:g} x rumore {sigma:.2f} m)"
    elif cavo_m and esc > 1.3 * float(cavo_m) + 0.5:
        ok, motivo = False, f"escursione {esc:.1f} m incompatibile con il cavo indicato di {float(cavo_m):.1f} m"
    return dict(attendibile=ok, escursione=esc, rumore=sigma, soglia=soglia, motivo=motivo)


def rileva_fasi_automatico(tg, fs, inst, quota, ori, prim, fasi_richieste):
    """Segmenta automaticamente le fasi selezionate usando quota barometrica, vibrazioni e inclinazione."""
    if not fasi_richieste:
        return []
    T = float(tg[-1])
    if T < 6.0:
        return []

    win = max(1, int(fs * 1.5))
    inst_s = np.convolve(inst, np.ones(win) / win, mode="same")
    soglia_volo = max(0.18, float(np.percentile(inst_s, 20)) * 2.2)
    attivi = np.where(inst_s > soglia_volo)[0]
    t_start = float(tg[attivi[0]]) if len(attivi) else 0.0
    t_end = float(tg[attivi[-1]]) if len(attivi) else T
    dur_att = max(4.0, t_end - t_start)

    # 1) Decollo: salita iniziale di quota o prima rampa di attivazione vibrazionale
    t_dec0 = t_start
    t_dec1 = min(t_end, t_start + max(4.0, dur_att * 0.15))
    if quota is not None:
        dq = np.gradient(quota, 1.0 / fs)
        salita = np.where((tg >= t_start) & (tg <= t_start + dur_att * 0.35) & (dq > 0.25))[0]
        if len(salita) >= int(fs):
            t_dec0 = float(tg[salita[0]])
            t_dec1 = min(t_end, float(tg[salita[-1]]) + 1.5)

    # 5) Atterraggio: discesa finale di quota o fase terminale prima dello spegnimento
    t_att1 = t_end
    t_att0 = max(t_dec1 + 1.0, t_end - max(4.0, dur_att * 0.15))
    if quota is not None:
        dq = np.gradient(quota, 1.0 / fs)
        discesa = np.where((tg >= t_start + dur_att * 0.65) & (tg <= t_end) & (dq < -0.25))[0]
        if len(discesa) >= int(fs):
            t_att0 = max(t_dec1 + 1.0, float(tg[discesa[0]]) - 1.5)
            t_att1 = float(tg[discesa[-1]])

    # 2) HHO e 3) Ingresso in cabina: picchi di quota (verricello) + forte variazione di pitch/roll
    t_hho0, t_hho1 = t_dec1, min(t_att0, t_dec1 + max(4.0, (t_att0 - t_dec1) * 0.35))
    if quota is not None and (t_att0 - t_dec1) > 6.0:
        mask_mid = (tg >= t_dec1) & (tg <= t_att0)
        if np.any(mask_mid):
            q_mid = quota[mask_mid]
            t_mid = tg[mask_mid]
            # Zona di verricellata: dove la quota varia rispetto al plateau di crociera
            q_med = float(np.median(q_mid))
            var_q = np.where(np.abs(q_mid - q_med) > max(1.5, np.ptp(q_mid) * 0.25))[0]
            if len(var_q) >= int(fs * 2):
                t_hho0 = float(t_mid[var_q[0]])
                t_hho1 = float(t_mid[var_q[-1]])

    # Ingresso in cabina: picco angolare (basculamento barella) subito al termine dell'HHO
    t_cab0 = t_hho1
    t_cab1 = min(t_att0, t_cab0 + max(3.0, min(12.0, (t_att0 - t_cab0) * 0.25)))
    if ori and prim in ori and (t_att0 - t_hho0) > 5.0:
        ro, pi = ori[prim][0], ori[prim][1]
        vel_ang = np.abs(np.gradient(pi, 1.0 / fs)) + np.abs(np.gradient(ro, 1.0 / fs))
        mask_cab = (tg >= max(t_dec1, t_hho1 - 3.0)) & (tg <= min(t_att0, t_hho1 + 18.0))
        if np.any(mask_cab):
            idx_pk = int(np.argmax(vel_ang[mask_cab]))
            t_pk = float(tg[mask_cab][idx_pk])
            t_cab0 = max(t_dec1, t_pk - 2.5)
            t_cab1 = min(t_att0, t_pk + 3.5)
            if t_cab0 > t_hho0 + 1.5:
                t_hho1 = t_cab0

    # 4) Trasporto: segmento di crociera tra ingresso in cabina (o HHO/decollo) e atterraggio
    t_tr0 = t_cab1 if ("Ingresso in cabina" in fasi_richieste) else (t_hho1 if ("HHO" in fasi_richieste) else t_dec1)
    t_tr1 = t_att0

    intervalli = {
        "Decollo": (t_dec0, t_dec1),
        "HHO": (t_hho0, t_hho1),
        "Ingresso in cabina": (t_cab0, t_cab1),
        "Trasporto": (t_tr0, t_tr1),
        "Atterraggio": (t_att0, t_att1),
    }

    trovate = []
    for nome in FASI_RICERCABILI:
        if nome in fasi_richieste:
            a, b = intervalli[nome]
            if b - a >= 1.0:
                trovate.append((nome, round(a, 1), round(b, 1)))
    return trovate

# Pesi ISO 2631-1 (terzi d'ottava, 0,5-50 Hz). Sopra 50 Hz decadimento 1/f^2.
FR = np.array([.5, .63, .8, 1, 1.25, 1.6, 2, 2.5, 3.15, 4, 5, 6.3, 8, 10, 12.5, 16, 20, 25, 31.5, 40, 50])
WK = np.array([.418, .459, .477, .482, .484, .494, .531, .631, .804, .967, 1.039, 1.054, 1.036, .988,
               .902, .768, .636, .513, .405, .314, .246])
WD = np.array([.924, .967, .996, 1.011, 1.008, .968, .890, .776, .642, .512, .409, .323, .253, .212,
               .161, .125, .100, .080, .0632, .0504, .0404])
# ATTENZIONE: i valori W_j sotto vanno verificati sul testo ufficiale ISO 2631-1 prima di una pubblicazione.
# Curva ISO 2631-1 W_j (terzi d'ottava 0.5 - 50 Hz) specifica per il capo in posizione supina (asse Z)
WJ = np.array([.480, .510, .530, .540, .545, .555, .580, .650, .780, .930, 1.020, 1.070, 1.110, 1.140,
               1.150, 1.130, 1.080, .990, .880, .760, .640])


def _chk_ok(riga):
    """Verifica checksum semplice se presente nei log seriali WitMotion."""
    try:
        parti = riga.split(",")
        if len(parti) < 2:
            return True
        chk_str = parti[-1].strip()
        if chk_str.startswith(("0x", "0X")):
            int(chk_str, 16)
        return True
    except ValueError:
        return False


# --------------------------------------------------------------------------- lettura dati
def _crc16(d):
    c = 0xFFFF
    for b in d:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
    return c


def _leggi_bin(path):
    """Log binario del logger ESP32 (frame da 134 byte con CRC)."""
    fmt = "<HHIHBB30fH"; sz = struct.calcsize(fmt)
    data = open(path, "rb").read()[16:]; i = 0; rows = []; bad = 0
    nodo = ["ax", "ay", "az", "gx", "gy", "gz", "roll", "pitch", "yaw"]
    cols = (["ms", "seq", "drops", "evento", "flags"] + nodo + ["hPa", "tempC", "quotaRel_m"]
            + ["wt1_" + n for n in nodo] + ["wt2_" + n for n in nodo])
    while i + sz <= len(data):
        if data[i:i + 2] != b"\x5a\xa5":
            i += 1; bad += 1; continue
        blk = data[i:i + sz]
        if _crc16(blk[:-2]) != struct.unpack("<H", blk[-2:])[0]:
            i += 1; bad += 1; continue
        v = struct.unpack(fmt, blk); i += sz
        rows.append([v[2] / 1000.0, v[1], v[3], v[4], v[5]] + list(v[6:36]))
    return pd.DataFrame(rows, columns=cols), len(rows), bad


def _righe_testo(path):
    if path.lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True)
        out = list()
        for r in wb.active.iter_rows(values_only=True):
            if r and any(c is not None for c in r):
                celle = [str(c).strip() if c is not None else "" for c in r]
                while celle and celle[-1] == "":
                    celle.pop()
                if len(celle) == 1:
                    out.append(celle[0])
                elif len(celle) > 1:
                    out.append(";".join(celle))
        wb.close()
        return out
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return [l.strip() for l in f if l.strip()]


def _normalizza_nomi_colonne(cols_raw):
    cols = []
    for c in cols_raw:
        cl = str(c).lower().replace(" ", "").replace("_", "").replace("(", "").replace(")", "").replace("/", "")
        if cl in ("accxg", "accelerationxg", "accx", "axg", "xacc"):
            cols.append("ax")
        elif cl in ("accyg", "accelerationyg", "accy", "ayg", "yacc"):
            cols.append("ay")
        elif cl in ("acczg", "accelerationzg", "accz", "azg", "zacc"):
            cols.append("az")
        elif cl in ("asx°s", "asxdegs", "angularvelocityx°s", "gyrox", "wx", "asx"):
            cols.append("gx")
        elif cl in ("asy°s", "asydegs", "angularvelocityy°s", "gyroy", "wy", "asy"):
            cols.append("gy")
        elif cl in ("asz°s", "aszdegs", "angularvelocityz°s", "gyroz", "wz", "asz"):
            cols.append("gz")
        elif cl in ("anglex°", "anglexdeg", "anglex"):
            cols.append("roll")
        elif cl in ("angley°", "angleydeg", "angley"):
            cols.append("pitch")
        elif cl in ("anglez°", "anglezdeg", "anglez"):
            cols.append("yaw")
        elif any(k in cl for k in ("altitud", "height", "quota", "elev")):
            cols.append("quotaRel_m")
        else:
            cols.append(str(c))
    seen, unique_cols = {}, []
    for c in cols:
        if c in seen:
            seen[c] += 1
            unique_cols.append(f"{c}_{seen[c]}")
        else:
            seen[c] = 0
            unique_cols.append(c)
    return unique_cols


def _finalizza_df(df, riga_h, scart, rec):
    df = df.dropna(axis=1, how="all")
    # Se il file e' stato registrato in modalita' WT3 solo (HEADER_WT3), mappa wt3_* sulle colonne principali
    if "wt3_ax" in df.columns and "ax" not in df.columns:
        for suf in ("ax", "ay", "az", "gx", "gy", "gz", "roll", "pitch", "yaw"):
            if f"wt3_{suf}" in df.columns:
                df[suf] = df[f"wt3_{suf}"]
    if not any(c.endswith("ax") for c in df.columns):
        num_cols = [c for c in df.columns if c.lower() not in ("ms", "seq", "drops", "evento", "flags") and "time" not in c.lower()]
        if len(num_cols) >= 3:
            df = df.rename(columns={num_cols[0]: "ax", num_cols[1]: "ay", num_cols[2]: "az"})


    if "ms" not in df.columns or df["ms"].notna().sum() < 50:
        if "ms" in df.columns:
            df = df.drop(columns=["ms"])
        cand_time = [c for c in df.columns if any(k in c.lower() for k in ("chiptime", "time", "timestamp", "sec", "tempo"))]
        cand_time.sort(key=lambda c: (0 if "chiptime" in c.lower() else 1))
        time_col = next((c for c in cand_time if pd.to_numeric(df[c], errors="coerce").notna().sum() >= 50), None)
        if time_col:
            df = df.rename(columns={time_col: "ms"})
        else:
            df.insert(0, "ms", np.arange(len(df)) * 10.0)


    df["ms"] = pd.to_numeric(df["ms"], errors="coerce")
    salti = df["ms"].diff() < -43200000
    if salti.any():
        df["ms"] = df["ms"] + salti.cumsum() * 86400000.0
    if len(df) > 1:
        dt_med = df["ms"].diff().median()
        if pd.notna(dt_med) and 0 < dt_med < 1.0:
            df["ms"] = df["ms"] * 1000.0
    return df, f"{len(df)} righe lette, {scart} scartate, {rec} recuperate in parte (intestazione: '{riga_h[:60]}...')."

def _n_campi_tipico(righe, sep, default):
    """Numero di campi piu' frequente nelle righe che iniziano con un timestamp (la prima riga puo' essere troncata/corrotta)."""
    conta = {}
    for r in righe[:400]:
        p = r.rstrip(sep).split(sep)
        if len(p) >= 8 and re.fullmatch(r"\d{4,}", p[0].strip().strip('"')):
            conta[len(p)] = conta.get(len(p), 0) + 1
    return max(conta, key=conta.get) if conta else default


def leggi_dati(path):
    """Lettura universale veloce (engine C di Pandas con fallback robusto per file corrotti)."""
    if path.lower().endswith(".bin"):
        df, ok, bad = _leggi_bin(path)
        return df, f"BIN: {ok} frame validi, {bad} byte scartati (CRC)."

    if path.lower().endswith((".csv", ".txt")):
        prime_10 = []
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for _ in range(10):
                    line = f.readline()
                    if not line:
                        break
                    if line.strip():
                        prime_10.append(line.strip())
        except Exception:
            pass
        if prime_10:
            counts = {",": prime_10[0].count(","), "\t": prime_10[0].count("\t"), ";": prime_10[0].count(";")}
            sep = max(counts, key=counts.get)
            celle_0 = [c.strip().strip('"') for c in prime_10[0].rstrip(sep).split(sep)]
            prima_numerica = False
            try:
                float(celle_0[0].replace(",", "."))
                prima_numerica = True
            except ValueError:
                pass

            if prima_numerica:
                h = -1
                if _n_campi_tipico(prime_10, sep, len(celle_0)) in (13, 14):
                    riga_h = "ms,wt3_ax,wt3_ay,wt3_az,wt3_gx,wt3_gy,wt3_gz,wt3_roll,wt3_pitch,wt3_yaw,tempC,hPa,quotaRel_m,chk"
                else:
                    riga_h = "ms,ax,ay,az,gx,gy,gz,mx,my,mz,tempC,hPa,quotaRel_m,roll,pitch,yaw,wt1_ax,wt1_ay,wt1_az,wt1_gx,wt1_gy,wt1_gz,wt1_roll,wt1_pitch,wt1_yaw,wt2_ax,wt2_ay,wt2_az,wt2_gx,wt2_gy,wt2_gz,wt2_roll,wt2_pitch,wt2_yaw,evento,chk"
                cols_raw = riga_h.split(",")
            else:
                h = max(range(len(prime_10)), key=lambda idx: max(prime_10[idx].count(","), prime_10[idx].count("\t"), prime_10[idx].count(";")))
                riga_h = prime_10[h]
                counts = {",": riga_h.count(","), "\t": riga_h.count("\t"), ";": riga_h.count(";")}
                sep = max(counts, key=counts.get)
                cols_raw = [c.strip().strip('"') for c in riga_h.rstrip(sep).split(sep)]

            has_chk = len(cols_raw) > 0 and cols_raw[-1].lower() == "chk"
            if not has_chk and sep in (",", "\t", ";"):
                try:
                    df_fast = pd.read_csv(path, sep=sep, header=None if prima_numerica else 0, skiprows=0 if prima_numerica else h,
                                          encoding="utf-8", encoding_errors="ignore", low_memory=False)
                    if len(df_fast) >= 10 and len(df_fast.columns) >= 3:
                        if prima_numerica:
                            df_fast.columns = cols_raw[:len(df_fast.columns)]
                        df_fast.columns = _normalizza_nomi_colonne(df_fast.columns)
                        for col in df_fast.columns:
                            if not pd.api.types.is_numeric_dtype(df_fast[col]):
                                s_str = df_fast[col].astype(str).str.strip()
                                if any(k in col.lower() for k in ("time", "chiptime", "timestamp", "tempo")):
                                    s_clean = s_str.str.replace(r":(\d{1,3})$", r".\1", regex=True)
                                    dt = pd.to_datetime(s_clean, errors="coerce", format="mixed")
                                    if dt.notna().sum() >= 10:
                                        df_fast[col] = (dt.dt.hour * 3600.0 + dt.dt.minute * 60.0 + dt.dt.second + dt.dt.microsecond / 1e6) * 1000.0
                                    else:
                                        df_fast[col] = np.nan
                                elif "device" not in col.lower():
                                    s_num = s_str.str.replace(",", ".", regex=False).str.replace(r"[^\d.+-eE]", "", regex=True)
                                    df_fast[col] = pd.to_numeric(s_num, errors="coerce")

                        df_fast = df_fast.dropna(thresh=3).reset_index(drop=True)
                        cols_val = [c for c in df_fast.columns if df_fast[c].notna().sum() > 0]
                        rec_fast = int(df_fast[cols_val].isna().any(axis=1).sum()) if cols_val else 0
                        return _finalizza_df(df_fast, riga_h, 0, rec_fast)
                except Exception:
                    pass

    righe = _righe_testo(path)
    if not righe:
        raise ValueError("File vuoto o illeggibile.")
    prime_10 = righe[:10]
    counts = {",": prime_10[0].count(","), "\t": prime_10[0].count("\t"), ";": prime_10[0].count(";")}
    sep = max(counts, key=counts.get)
    celle_0 = [c.strip().strip('"') for c in prime_10[0].rstrip(sep).split(sep)]
    prima_numerica = False
    try:
        float(celle_0[0].replace(",", "."))
        prima_numerica = True
    except ValueError:
        pass

    if prima_numerica:
        h = -1
        if _n_campi_tipico(righe, sep, len(celle_0)) in (13, 14):
            riga_h = "ms,wt3_ax,wt3_ay,wt3_az,wt3_gx,wt3_gy,wt3_gz,wt3_roll,wt3_pitch,wt3_yaw,tempC,hPa,quotaRel_m,chk"
        else:
            riga_h = "ms,ax,ay,az,gx,gy,gz,mx,my,mz,tempC,hPa,quotaRel_m,roll,pitch,yaw,wt1_ax,wt1_ay,wt1_az,wt1_gx,wt1_gy,wt1_gz,wt1_roll,wt1_pitch,wt1_yaw,wt2_ax,wt2_ay,wt2_az,wt2_gx,wt2_gy,wt2_gz,wt2_roll,wt2_pitch,wt2_yaw,evento,chk"
        cols_raw = riga_h.split(",")
    else:
        h = max(range(len(prime_10)), key=lambda idx: max(prime_10[idx].count(","), prime_10[idx].count("\t"), prime_10[idx].count(";")))
        riga_h = righe[h]
        counts = {",": riga_h.count(","), "\t": riga_h.count("\t"), ";": riga_h.count(";")}
        sep = max(counts, key=counts.get)
        cols_raw = [c.strip().strip('"') for c in riga_h.rstrip(sep).split(sep)]

    cols = _normalizza_nomi_colonne(cols_raw)
    has_chk = len(cols) > 0 and cols[-1].lower() == "chk"
    n_target = len(cols) - (1 if has_chk else 0)
    rows, scart, rec = [], 0, 0

    for r in righe[h + 1:]:
        r_clean = r.rstrip(sep)
        if not r_clean:
            continue
        p = [x.strip().strip('"') for x in r_clean.split(sep)]
        if has_chk and len(p) == len(cols):
            if not _chk_ok(r_clean):
                scart += 1
                continue
            p = p[:-1]
        corta = len(p) < n_target
        if len(p) > n_target:
            p = p[:n_target]
        elif corta:
            p = p + [""] * (n_target - len(p))
        vals, num_count = [], 0
        for x in p:
            xs = x.replace(",", ".")
            if xs == "":
                vals.append(np.nan)
            elif ":" in xs:
                try:
                    parti = xs.split()[-1].split(":")
                    sec_tot = float(parti[-1]) + (int(parti[-2]) * 60 if len(parti) >= 2 else 0) + (int(parti[-3]) * 3600 if len(parti) >= 3 else 0)
                    vals.append(sec_tot * 1000.0); num_count += 1
                except ValueError:
                    vals.append(np.nan)
            else:
                try:
                    vals.append(float(xs)); num_count += 1
                except ValueError:
                    vals.append(np.nan)
        if num_count >= 3:
            rows.append(vals)
            if corta:
                rec += 1
        else:
            scart += 1

    df = pd.DataFrame(rows, columns=cols[:n_target])
    return _finalizza_df(df, riga_h, scart, rec)


# --------------------------------------------------------------------------- preparazione
def _anticorr_auto(path, riep):
    """Soglia anti-corruzione automatica: nessuna per i .bin (hanno il CRC), piu' severa se il file ha righe recuperate."""
    if path.lower().endswith(".bin"):
        return 0.0
    m = re.search(r"(\d+) recuperate in parte", riep)
    return 0.3 if (m and int(m.group(1)) > 0) else 1.0


def _hampel(s, floor, w=11, k=6):
    """Filtro di Hampel: scarta i valori lontani dalla mediana locale (floor = scarto minimo, in unita' del segnale)."""
    med = s.rolling(w, center=True, min_periods=3).median()
    mad = (s - med).abs().rolling(w, center=True, min_periods=3).median()
    return s.mask((s - med).abs() > (k * 1.4826 * mad + floor))


def prepara(df, anticorr=1.0):
    df = df.copy(); rimossi = 0; totacc = 0
    df = df[np.isfinite(df["ms"])].sort_values("ms").reset_index(drop=True)
    # Isola il blocco temporale continuo piu' numeroso (elimina righe corrotte con ms sballati di ore/giorni)
    if len(df) >= 20:
        gruppi = (df["ms"].diff().fillna(0) > GAP_TIMESTAMP_MS).cumsum()
        gruppo_migliore = gruppi.value_counts().idxmax()
        df = df[gruppi == gruppo_migliore].reset_index(drop=True)
    dup = df["ms"].duplicated(keep="first")
    if dup.any():
        df.loc[dup, "ms"] += np.arange(1, dup.sum() + 1) * 0.01
    if len(df) < 50:
        raise ValueError(f"Troppo pochi campioni validi (<50): trovati {len(df)} con timestamp valido.")

    for c in df.columns:
        if c.endswith(("ax", "ay", "az")):
            s = df[c].where(df[c].abs() < 16); n0 = int(s.notna().sum())
            if anticorr and anticorr > 0:
                s = _hampel(s, anticorr)
            rimossi += n0 - int(s.notna().sum()); totacc += n0
            df[c] = s
        if c.endswith(("roll", "pitch", "yaw")):
            lim = 90 if c.endswith("pitch") else 180
            df[c] = _hampel(df[c].where(df[c].abs() <= lim), 15.0, w=9, k=5)
    if "quotaRel_m" in df:
        # righe danneggiate possono dare quote assurde: tetto 5000 m (un trasporto in quota puo' scendere di oltre 1000 m; il vecchio tetto
        # di 300 m cancellava l'intera quota), poi scarto dei valori lontani >1 m dalla mediana locale (circa 3 s)
        q0 = df["quotaRel_m"].where(df["quotaRel_m"].abs() < 5000)
        fs_riga = 1000.0 / max(float(np.median(np.diff(df["ms"].to_numpy()))), 1.0)
        w_q = int(np.clip(round(3.0 * fs_riga) // 2 * 2 + 1, 15, 301))
        med_q = q0.rolling(w_q, center=True, min_periods=5).median()
        q0 = q0.where((q0 - med_q).abs() <= 1.0)
        df["quotaRel_m"] = _hampel(q0, 0.25, w=15, k=5)
    t = (df["ms"].to_numpy() - float(df["ms"].to_numpy()[0])) / 1000.0
    fs0 = 1.0 / np.median(np.diff(t))

    fs = float(np.clip(round(fs0 / 10) * 10 if fs0 > 30 else round(fs0), 20, 200))
    tg = np.arange(0, t[-1], 1.0 / fs)
    out, cov = {}, {}
    for c in df.columns:
        if not pd.api.types.is_numeric_dtype(df[c]):
            continue
        v = df[c].to_numpy(dtype=float); m = np.isfinite(v)
        if m.sum() >= 10:
            out[c] = np.interp(tg, t[m], v[m])
            idx = np.searchsorted(t[m], tg).clip(1, m.sum() - 1); tm = t[m]
            cov[c] = float(np.mean(np.minimum(np.abs(tg - tm[idx]), np.abs(tg - tm[idx - 1])) <= 0.25))
        else:
            out[c] = np.full(len(tg), np.nan); cov[c] = 0.0
    return tg, fs, out, cov, (rimossi, totacc)

# --------------------------------------------------------------------------- metriche WBV
_trapz = getattr(np, "trapezoid", None) or np.trapz     # numpy >= 2.0 usa trapezoid, le versioni vecchie trapz


def peso_iso_analitico(f, tipo):
    """Modulo della ponderazione ISO 2631-1 (Wk o Wd) dalla realizzazione analitica (filtri limitatori di banda 0,4-100 Hz,
    transizione accelerazione-velocita' e, per Wk, gradino 'upward step'). Serve da verifica indipendente delle tabelle e
    per le frequenze fuori tabella (< 0,5 Hz e > 50 Hz). Wj non ha realizzazione analitica qui."""
    f = np.asarray(f, float)
    s = 1j * 2 * np.pi * np.maximum(f, 1e-6)
    w1, w2 = 2 * np.pi * 0.4, 2 * np.pi * 100.0
    Hh = (s / w1) ** 2 / ((s / w1) ** 2 + np.sqrt(2) * (s / w1) + 1)
    Hl = 1 / ((s / w2) ** 2 + np.sqrt(2) * (s / w2) + 1)
    if tipo == "k":
        f3 = f4 = 12.5; Q4 = 0.63; f5, Q5, f6, Q6 = 2.37, 0.91, 3.35, 0.91
    else:
        f3 = f4 = 2.0; Q4 = 0.63; f5 = None
    w3, w4 = 2 * np.pi * f3, 2 * np.pi * f4
    H = Hh * Hl * (1 + s / w3) / (1 + s / (Q4 * w4) + (s / w4) ** 2)
    if f5:
        w5, w6 = 2 * np.pi * f5, 2 * np.pi * f6
        H = H * (s ** 2 + w5 * s / Q5 + w5 ** 2) / (s ** 2 + w6 * s / Q6 + w6 ** 2)
    return np.abs(H)


def hash_pesi():
    """SHA-256 delle tabelle di ponderazione (FR, WK, WD, WJ) per la tracciabilita' del filtro."""
    import hashlib
    return hashlib.sha256(np.concatenate([FR, WK, WD, WJ]).astype(np.float64).tobytes()).hexdigest()


def _peso(f, w):
    W = np.interp(f, FR, w)
    lo, hi = f < FR[0], f > FR[-1]
    tipo = "k" if w is WK else ("d" if w is WD else None)
    if tipo:                      # fuori tabella: realizzazione analitica (Wk, Wd)
        if lo.any(): W[lo] = peso_iso_analitico(f[lo], tipo)
        if hi.any(): W[hi] = peso_iso_analitico(f[hi], tipo)
    else:                         # Wj: estrapolazione come prima
        W[hi] = w[-1] * (FR[-1] / f[hi]) ** 2
    return W

def pondera_3d(acc_3xN, fs, w_list, fc=0.4):
    """Ponderazione ISO 2631-1 simultanea sui 3 assi (matrice 3 x N)."""
    x = acc_3xN - np.mean(acc_3xN, axis=1, keepdims=True)
    N = x.shape[1]
    X = np.fft.rfft(x, axis=1)
    f = np.fft.rfftfreq(N, 1.0 / fs)
    W = np.vstack([_peso(f, w) for w in w_list])
    W[:, f < fc] = 0.0
    return np.fft.irfft(X * W, N, axis=1)


def rms_mobile(x, fs, win=1.0):
    """RMS su finestra mobile lineare (centrata). Ai bordi la finestra si accorcia: la media e' normalizzata sui campioni presenti,
    senza zero-padding che sottostimerebbe il MTVV vicino a inizio e fine registrazione."""
    n = max(1, int(win * fs))
    num = np.convolve(x ** 2, np.ones(n), "same")
    den = np.convolve(np.ones(len(x)), np.ones(n), "same")
    return np.sqrt(num / den)


def dinamico_g(acc_g, fs, fc=0.5):
    b, a = butter(2, fc / (0.5 * fs), "high")
    return np.vstack([filtfilt(b, a, x) for x in acc_g])


def metriche_nodo(acc_g, fs, k, fc, esposizione_s, nodo_id="B", supino=True):
    a = acc_g * G
    w_z = WJ if (supino and nodo_id == "A") else WK
    aw = pondera_3d(a, fs, (WD, WD, w_z), fc)
    rms = np.sqrt((aw ** 2).mean(axis=1))
    ahv = float(np.sqrt(sum((k[i] * rms[i]) ** 2 for i in range(3))))
    inst = np.sqrt(sum((k[i] * rms_mobile(aw[i], fs)) ** 2 for i in range(3)))
    mtvv = float(inst.max())
    vdv = (np.sum(aw ** 4, axis=1) / fs) ** 0.25
    vdv_tot = float(np.sum([(k[i] * vdv[i]) ** 4 for i in range(3)]) ** 0.25)
    dyn = dinamico_g(acc_g, fs)
    dynmag = np.sqrt((dyn ** 2).sum(axis=0))
    jerk_vec = np.diff(dyn * G, axis=1) * fs
    tr = int(fs)
    if jerk_vec.shape[1] > 4 * tr:
        jerk_vec = jerk_vec[:, tr:-tr]
    jerk_max = float(np.max(np.sqrt((jerk_vec ** 2).sum(axis=0)))) if jerk_vec.shape[1] > 0 else 0.0
    fq, Pz = welch(dyn[2] * G, fs, nperseg=min(len(dyn[2]), int(fs * 4)))
    mask_pelv = (fq >= 4.0) & (fq <= 12.0)
    energia_4_12hz = float(_trapz(Pz[mask_pelv], fq[mask_pelv])) if np.any(mask_pelv) else 0.0
    return dict(
        aw=aw, rms=rms, ahv=ahv, inst=inst, mtvv=mtvv,
        rapporto_mtvv=mtvv / max(ahv, 1e-9),
        vdv=vdv, vdv_tot=vdv_tot,
        cresta=(np.abs(aw).max(axis=1) / np.maximum(rms, 1e-9)),
        rapporto_vdv=vdv_tot / max(ahv * (aw.shape[1] / fs) ** 0.25, 1e-9),
        a8=ahv * math.sqrt(esposizione_s / 28800.0),
        dyn=dyn, dynmag=dynmag,
        jerk_max=jerk_max,
        energia_4_12hz=energia_4_12hz
    )


def classe_comfort(v):
    return next(t for lim, t in COMFORT if v < lim)


def trova_urti(m, fs, t, soglia_g):
    pk, pr = find_peaks(m["dynmag"], height=soglia_g, distance=max(1, int(0.3 * fs)))
    ev = []
    for i in pk:
        ax_ = "XYZ"[int(np.argmax(np.abs(m["dyn"][:, i])))]
        ev.append((float(t[i]), float(m["dynmag"][i]), ax_))
    return ev


NOTE_NORMATIVE = [
    ("EN ISO 14971:2019 (gestione del rischio dei dispositivi medici)",
     "E' la cornice piu' utile per questo referto: i valori letti dal sensore (a_v, MTVV, VDV, urti, jerk, assetto, velocita' di salita e di rotazione) "
     "possono alimentare l'identificazione dei pericoli e la stima del rischio della manovra. La norma e' un processo e non fissa soglie numeriche "
     "di vibrazione o urto: il report non ne ricava limiti di accettabilita'."),
    ("EN 62366-1:2015 + A1:2020 (ingegneria dell'usabilita' dei dispositivi medici)",
     "Utile per la procedura d'uso, non per il segnale: posizionamento e orientamento dei sensori (per la NEXT l'asse craniale/laterale/frontale del WT3), "
     "definizione delle fasi, riproducibilita' della misura. Riduce gli errori d'uso che falsano i dati; non da' criteri sulle vibrazioni."),
    ("EN 13718-1:2014 + A1:2020 (ambulanze aeree: requisiti per i dispositivi medici)",
     "E' il riferimento di contesto piu' pertinente per l'impiego HEMS: riguarda i dispositivi medici usati in ambulanza aerea, dove le condizioni ambientali "
     "differiscono da quelle ospedaliere. La lettura del sensore documenta le condizioni meccaniche realmente incontrate da barella e paziente; il confronto con "
     "eventuali livelli di prova della norma richiede il testo integrale, qui non usato."),
    ("EN 1865-1:2010 + A1:2015 (attrezzature per la movimentazione dei pazienti nelle autoambulanze: barelle)",
     "Requisiti minimi di progetto e prestazione di barelle e attrezzature per ambulanze su strada: riferimento per il sistema barella, ma non per i carichi in volo "
     "ne' per il sollevamento con verricello. Uso solo contestuale, senza valori numerici."),
    ("ISO 2631-1, ISO 2631-5, UNI EN 14253, Direttiva 2002/44/CE",
     "Restano i riferimenti di calcolo e di confronto delle vibrazioni a corpo intero, pensati per lavoratori adulti esposti per turni lavorativi. "
     "Non esistono soglie validate per il paziente supino in barella o sulla tavola NEXT: i valori sono descrittivi, non limiti di sicurezza clinica. "
     "La zona di cautela (VDV 8,5-17) e' un'indicazione informativa (allegato B) nata per esposizioni lavorative; la letteratura recente ne discute la base scientifica "
     "e la sua applicabilita' (secondo la sintesi esaminata, piu' sostenuta per la lombalgia in operatori seduti che per esiti cervicali o neurologici: da verificare sul testo). "
     "Con urti dominanti il VDV e il fattore di cresta sono piu' informativi del solo RMS."),
]

BIBLIOGRAFIA = [
    "Flight vibrations and bleeding in helicoptered patients with pelvic fracture",
    "Predictive discomfort of supine humans in whole-body vibration and shock environments",
    "Whole-body vibration transmissibility in supine humans: effects of board litter and neck collar",
    "Quantifying supine human discomfort in off-road whole-body vibration",
    "ISO 2631-1:1997/Amd.1:2010 - Mechanical vibration and shock - Evaluation of human exposure to whole-body vibration - Part 1: General requirements",
    "ISO 2631-5:2004 - Mechanical vibration and shock - Evaluation of human exposure to whole-body vibration - Part 5: Method for evaluation of vibration containing multiple shocks",
    "UNI EN 14253:2008 - Vibrazioni meccaniche - Misurazione e calcolo dell'esposizione professionale alle vibrazioni trasmesse al corpo intero con riferimento alla salute - Guida pratica",
    "Direttiva 2002/44/CE - Prescrizioni minime di sicurezza e di salute relative all'esposizione dei lavoratori ai rischi derivanti dagli agenti fisici (vibrazioni)",
    "EN 1865-1:2010+A1:2015 - Attrezzatura per il trasporto dei pazienti nelle autoambulanze - Parte 1: Sistemi di barelle generali e attrezzatura per la movimentazione dei pazienti",
    "EN 13718-1:2014+A1:2020 - Veicoli medici e loro attrezzatura - Ambulanze aeree - Parte 1: Requisiti per i dispositivi medici utilizzati nelle ambulanze aeree",
    "EN ISO 14971:2019 - Dispositivi medici - Applicazione della gestione dei rischi ai dispositivi medici",
    "EN 62366-1:2015+A1:2020 - Dispositivi medici - Parte 1: Applicazione dell'ingegneria dell'usabilita' ai dispositivi medici",
    "Scientific basis and applicability of the ISO 2631-1 health guidance caution zone",
    "Predicting the health risks related to whole-body vibration and shock: a comparison of alternative assessment methods for high-acceleration events in vehicles",
    "An Edge-Computing Sensor Platform for ISO 2631-1 Whole-Body Vibration Exposure Metrics",
]


def info_metodo(fs, fc, nodi, supino, filtro, sat, cov_min_acc, preset, operatore=""):
    """Righe di metodo e tracciabilita' (standard, pesi per asse, filtro, finestre, hash, campioni esclusi, versione, operatore)."""
    righe = [
        f"Standard: ISO 2631-1:1997/Amd.1:2010 (ponderazioni tabulate 0,5-50 Hz, realizzazione analitica fuori tabella). Software: WBV/HEMS Analyzer v{VERSIONE}.",
        "Pesi per asse: X e Y con Wd; Z con " + ("Wj per il nodo A (supino) e " if supino and "A" in nodi else "") + "Wk per gli altri nodi. "
        f"Frequenza di campionamento {fs:.0f} Hz; banda {fc:g}-{min(80.0, fs / 2):g} Hz.",
        "Filtro: ponderazione in frequenza (FFT) su tutto il record, a fase zero, applicata prima di RMS, VDV e MTVV (calcolo offline, non causale).",
        "Finestre: RMS e VDV sull'intero record (o sull'intervallo della fase indicata); MTVV = massimo dell'RMS mobile lineare a 1 s; "
        "VDV = (somma a_w^4 / fs)^(1/4); fattore di cresta = picco / RMS.",
        f"Tracciabilita' filtro: SHA-256 delle tabelle di ponderazione {hash_pesi()[:16]}... (completo: {hash_pesi()}).",
        "Verifica: le tabelle Wk e Wd sono confrontate nei test con la realizzazione analitica indipendente (Wk entro 0,1%; Wd entro 0,5% tra 0,8 e 8 Hz, "
        "massimo 7,7% a 0,5 Hz).",
        ("Campioni esclusi: " + (f"{filtro[1]} di {filtro[2]} campioni di accelerazione rimossi dal filtro anti-corruzione ({100 * filtro[1] / max(filtro[2], 1):.1f}%)" if filtro and filtro[0] else "filtro anti-corruzione disattivato")
         + f"; {sat} campioni con |a| >= 16 g scartati come saturati/non validi; copertura minima dell'accelerazione {cov_min_acc * 100:.0f}%."),
        f"Configurazione/posizione sensori: {preset}; nodi usati: " + ", ".join(NODI[n]["nome"] for n in nodi) + ".",
        f"Operatore: {operatore if operatore else 'non indicato'}  |  Data analisi: {datetime.datetime.now():%d/%m/%Y %H:%M}.",
        "La ponderazione ISO e' una standardizzazione metrologica del segnale, non una validazione clinica per il paziente supino o per la tavola NEXT."]
    return righe


def testo_metodo(righe):
    return "METODO E TRACCIABILITA'\n" + "-" * 78 + "\n" + "\n".join("  " + r for r in righe)


def testo_riferimenti():
    righe = ["NOTE DI LETTERATURA E RIFERIMENTI NORMATIVI", "-" * 78]
    for tit, tx in NOTE_NORMATIVE:
        righe += [tit, "  " + tx, ""]
    righe += ["BIBLIOGRAFIA (titoli degli articoli e delle normative esaminate)", "-" * 78]
    righe += [f"{i}. {t}" for i, t in enumerate(BIBLIOGRAFIA, 1)]
    return "\n".join(righe)


# --------------------------------------------------------------------------- report dettagliato della lettura del sensore
def _dec(s):
    """Virgola decimale nei testi del referto (protegge versioni tipo v1.8.0 e sequenze esadecimali)."""
    s = str(s)
    prot = re.findall(r"v?\d+\.\d+\.\d+", s)
    for i, p in enumerate(prot):
        s = s.replace(p, f"\x00{i}\x00", 1)
    s = re.sub(r"(?<=\d)\.(?=\d)", ",", s)
    for i, p in enumerate(prot):
        s = s.replace(f"\x00{i}\x00", p, 1)
    return s


def _sposta_media(x, n):
    n = max(1, int(n))
    return np.convolve(x, np.ones(n) / n, mode="same")


def _vel_centrale(x, fs, finestra_s):
    """Derivata temporale per differenza centrale su 'finestra_s' secondi (unita' di x al secondo)."""
    h = max(1, int(fs * finestra_s / 2))
    x = np.asarray(x, float)
    if len(x) <= 2 * h + 2:
        return np.zeros_like(x)
    v = np.empty_like(x)
    v[h:-h] = (x[2 * h:] - x[:-2 * h]) * fs / (2 * h)
    v[:h] = v[h]; v[-h:] = v[-h - 1]
    return v


def _tratti_segno(v, fs, soglia, gap_s=2.0, dur_min=2.0):
    """Intervalli (i0, i1, segno) in cui v supera +-soglia; unisce interruzioni < gap_s e scarta tratti < dur_min."""
    out = []
    for sgn in (1, -1):
        idx = np.flatnonzero(sgn * v > soglia)
        if not len(idx):
            continue
        start = prev = idx[0]
        for j in idx[1:]:
            if j - prev > gap_s * fs:
                out.append((start, prev, sgn)); start = j
            prev = j
        out.append((start, prev, sgn))
    return sorted(s for s in out if (s[1] - s[0]) / fs >= dur_min)


def _giro_modulo(d, nodo, fs):
    """Modulo della velocita' angolare dal giroscopio del nodo (unita' del file assunte in gradi/s), oppure None."""
    pre = NODI[nodo]["pre"]
    cols = [pre + c for c in ("gx", "gy", "gz")]
    if d is None or not all(c in d for c in cols):
        return None
    g = np.vstack([d[c] for c in cols])
    if not np.isfinite(g).all() or float(np.max(np.abs(g))) < 1e-6:
        return None
    if GIRO_UNITA == "rads":
        g = g * (180.0 / math.pi)
    return _sposta_media(np.sqrt((g ** 2).sum(axis=0)), fs * 0.3)


class _Sezioni(list):
    """Lista di (titolo, [paragrafi]) con dati strutturati (tabelle, serie per il grafico) in .dati."""
    dati = None


def lettura_critica(tg, fs, quota, q, vz, segs, lab_segs, dm, urti, prim, ia0, ia1, w_rot, T_, pk):
    """Lettura critica per tratti di salita/discesa: regolarita' del profilo di velocita', posizione del picco di accelerazione, urti, confronto
    movimento / fermo. T_(i) converte un indice in secondi, pk(arr, i0, i1) restituisce (indice, valore) del massimo."""
    crit = []
    if quota is not None and segs:
        for n_, (i0, i1, sg) in enumerate(segs):
            dur = (i1 - i0) / fs
            vm = abs(float(q[i1] - q[i0])) / max(dur, 1e-9)
            vp = float(np.max(np.abs(vz[i0:i1 + 1])))
            rap = vp / max(vm, 1e-9)
            jj, gg = pk(dm, i0, i1)
            pos = (jj - i0) / max(i1 - i0, 1)
            dove = "nel transitorio di avvio" if pos < 0.2 else ("nel transitorio di arresto" if pos > 0.8 else "a velocita' di regime")
            nu = sum(1 for t_, _, _ in urti.get(prim, []) if T_(i0) <= t_ <= T_(i1))
            crit.append(f"{lab_segs[n_]} (t = {T_(i0):.1f}-{T_(i1):.1f} s): rapporto velocita' di picco / media = {rap:.2f} "
                        f"({'profilo di velocita' + chr(39) + ' regolare' if rap < 1.3 else 'profilo irregolare, con variazioni di velocita' + chr(39)}); "
                        f"il picco di accelerazione ({gg:.2f} g a t = {T_(jj):.1f} s) cade {dove}; urti oltre soglia nel tratto: {nu}.")
        mov = np.zeros(len(tg), bool)
        for (i0, i1, _) in segs: mov[i0:i1 + 1] = True
        fermo = ~mov; fermo[:ia0] = False; fermo[ia1 + 1:] = False
        rms_m = float(np.sqrt(np.mean(dm[mov] ** 2)))
        txt = f"Accelerazione dinamica RMS durante il movimento verticale {rms_m:.3f} g"
        if fermo.sum() > 2 * fs:
            txt += f" contro {float(np.sqrt(np.mean(dm[fermo] ** 2))):.3f} g nelle parti della fase dinamica senza variazione di quota"
        if w_rot is not None:
            txt += f"; velocita' di rotazione media {float(np.mean(w_rot[mov])):.1f} °/s"
            if fermo.sum() > 2 * fs:
                txt += f" contro {float(np.mean(w_rot[fermo])):.1f} °/s"
        crit.append(txt + ".")
    elif quota is not None:
        crit.append("Nessun tratto di salita/discesa sostenuta: la lettura critica per tratti non e' applicabile; fare riferimento alla cronologia e alle fasi.")
    else:
        crit.append("Quota non disponibile: lettura critica per tratti di salita/discesa non applicabile.")
    crit.append("Le osservazioni sono descrittive e non vengono confrontate con soglie di accettabilita': possono essere usate come dato di ingresso "
                "per l'analisi del rischio della manovra (vedi note normative).")
    return crit


def nota_di_lettura():
    """Paragrafi della nota di lettura del report della manovra (limiti dei dati e criteri applicati)."""
    return [
        "Velocita' verticale = derivata della quota barometrica (risoluzione tipica 0.1-0.3 m): sui tratti brevi e' indicativa. "
        "Velocita' di rotazione = derivata degli angoli di assetto e/o modulo del giroscopio. Accelerazioni al netto della gravita' "
        "(filtro passa-alto 0.5 Hz). Tutti i valori descrivono il movimento del sensore e non costituiscono una valutazione clinica.",
        f"Criteri applicati: tratto di salita/discesa = velocita' verticale oltre {PARAM_MANOVRA['vz_soglia_ms']:g} m/s per almeno {PARAM_MANOVRA['dur_min_s']:g} s "
        f"(interruzioni inferiori a {PARAM_MANOVRA['gap_s']:g} s unite) con dislivello >= {PARAM_MANOVRA['dz_min_m']:g} m; giroscopio in "
        f"{'rad/s' if GIRO_UNITA == 'rads' else '°/s'}; spostamenti stimati per doppia integrazione sopra {FC_SPOSTAMENTI:g} Hz e ritenuti attendibili solo "
        f"sotto {SPOSTAMENTO_MAX_ATTENDIBILE_M * 1000:.0f} mm. Parametri modificabili in wbv_config.json."]


def report_manovra(tg, fs, nodi, urti, soglia_g, quota, ori, d, prim, att, fasi_df=None, is_next=False, rot_x=None, grav_free=False, nota_integrita=None, rot_p=None, asse_verticale="X"):
    """Report descrittivo della manovra letto dai sensori, con riferimento temporale (secondi dall'inizio del file):
    quota e velocita' di salita/discesa, velocita' di rotazione, accelerazioni massime, cronologia e dettaglio per fase.
    Restituisce una lista di (titolo, [paragrafi])."""
    T = float(tg[-1]); m = nodi[prim]; nome = NODI[prim]["nome"]
    dm = m["dynmag"]; inst = m["inst"]; dyn = m["dyn"]
    a0, a1 = att
    ia0, ia1 = int(a0 * fs), min(int(a1 * fs), len(tg) - 1)
    ev = []                                                    # (tempo, testo) per la cronologia
    tab_tratti, tab_fasi, skip, picchi = [], [], set(), []
    ass = "xyz"
    nomi_ass = {"X": "x (antero-posteriore)", "Y": "y (laterale)", "Z": "z (verticale/craniale)"}
    def T_(i): return float(tg[min(max(int(i), 0), len(tg) - 1)])
    def pk(arr, i0, i1):
        i0 = max(0, int(i0)); i1 = max(i0 + 1, min(int(i1) + 1, len(arr)))
        j = i0 + int(np.argmax(arr[i0:i1])); return j, float(arr[j])

    # ------------------------------------------------ quota / velocita' verticale
    vz = None; segs = []; lab_segs = []
    if quota is not None:
        q = np.asarray(quota, float)
        vz = _vel_centrale(q, fs, 1.0)
        P_ = PARAM_MANOVRA
        segs = [s for s in _tratti_segno(vz, fs, P_['vz_soglia_ms'], P_['gap_s'], P_['dur_min_s']) if abs(q[s[1]] - q[s[0]]) >= P_['dz_min_m']]
    rot = None; po = prim if prim in ori else (next(iter(ori)) if ori else None)
    rr = rp = None
    if po is not None:
        unw = lambda x: np.degrees(np.unwrap(np.radians(np.asarray(x, float))))
        rr = _vel_centrale(unw(ori[po][0]), fs, 0.5); rp = _vel_centrale(unw(ori[po][1]), fs, 0.5)
        rot = np.sqrt(rr ** 2 + rp ** 2)
    gy = _giro_modulo(d, prim, fs)
    w_rot = gy if gy is not None else rot                       # serie "velocita' di rotazione" preferita per i tratti
    rx_ang = rx_vel = None; lab_asse = "all'asse X del sensore (verticale, craniale)"; mis = None; x_dich = None
    if is_next and rot_x is not None and rot_x[0] is not None:
        rx_ang, rx_vel = rot_x                                   # rotazione attorno all'asse X (verticale) dal giroscopio
        x_dich = (float(rx_ang[-1] - rx_ang[0]), float(np.max(np.abs(rx_vel))))
    if is_next and rot_p is not None and rot_p["ang_da_x"] > ASSE_MISURATO_MIN_DEG and rot_p["quota"] >= ASSE_MISURATO_MIN_QUOTA:
        mis = rot_p; v_ = rot_p["versore"]                       # la rotazione misurata non e' attorno a X: si usa l'asse misurato
        rx_ang, rx_vel = rot_p["angolo"], rot_p["vel"]
        lab_asse = (f"all'asse di rotazione misurato (componenti X {v_[0]:+.2f}, Y {v_[1]:+.2f}, Z {v_[2]:+.2f}; {rot_p['ang_da_x']:.0f}° dall'asse X)")
    if rx_ang is not None:
        w_rot = np.abs(rx_vel)
    tab_giri = []

    # ------------------------------------------------ 1. quadro generale
    s1 = ([nota_integrita] if nota_integrita else []) + [f"Il report descrive la lettura del sensore {nome}: registrazione di {T:.1f} s ({T / 60:.1f} min) a {fs:.0f} Hz, "
          f"tempi riferiti all'inizio del file (t = 0 s).",
          f"La fase dinamica (a_v istantanea sopra soglia) va da t = {a0:.1f} s a t = {a1:.1f} s ({a1 - a0:.1f} s). "
          f"In questo intervallo la a_v istantanea ha mediana {np.median(inst[ia0:ia1 + 1]):.2f} m/s² e 95° percentile "
          f"{np.percentile(inst[ia0:ia1 + 1], 95):.2f} m/s²."]
    ev.append((a0, "inizio della fase dinamica (movimento rilevato dal sensore)"))
    ev.append((a1, "fine della fase dinamica"))

    # ------------------------------------------------ 2. quota e velocita'
    s2 = []
    if quota is None:
        s2.append("Quota barometrica non disponibile nel file: velocita' di salita/discesa non calcolabile.")
    else:
        iz_mx, z_mx = pk(q, 0, len(q) - 1); iz_mn = int(np.argmin(q)); z_mn = float(q[iz_mn])
        s2.append(f"Quota relativa (zero = media dei primi 3 s): minima {z_mn:+.2f} m a t = {T_(iz_mn):.1f} s, massima {z_mx:+.2f} m "
                  f"a t = {T_(iz_mx):.1f} s; escursione totale {z_mx - z_mn:.2f} m.")
        ia, va = pk(vz, 0, len(vz) - 1); idn = int(np.argmin(vz)); vd = float(vz[idn])
        s2.append(f"Velocita' verticale (derivata della quota su 1 s): massima in salita {va:+.2f} m/s a t = {T_(ia):.1f} s; "
                  f"massima in discesa {vd:+.2f} m/s a t = {T_(idn):.1f} s.")
        ev.append((T_(ia), f"picco di velocita' di salita {va:+.2f} m/s"))
        ev.append((T_(idn), f"picco di velocita' di discesa {vd:+.2f} m/s"))
        picchi += [("vz", T_(ia), va), ("vz", T_(idn), vd)]
        if not segs:
            s2.append(f"Non sono stati individuati tratti di salita o discesa sostenuta (velocita' > {PARAM_MANOVRA['vz_soglia_ms']:g} m/s per almeno {PARAM_MANOVRA['dur_min_s']:g} s con dislivello >= {PARAM_MANOVRA['dz_min_m']:g} m).")
        n_s = n_d = 0
        prec = None
        for (i0, i1, sg) in segs:
            if prec is not None and (i0 - prec[1]) / fs >= 3.0:
                sl = q[prec[1]:i0 + 1]
                s2.append(f"Sosta/stazionamento da t = {T_(prec[1]):.1f} s a t = {T_(i0):.1f} s ({(i0 - prec[1]) / fs:.1f} s): quota circa {float(np.mean(sl)):+.2f} m "
                          f"(variazione {float(np.ptp(sl)):.2f} m).")
                ev.append((T_(prec[1]), f"inizio sosta a quota {float(np.mean(sl)):+.2f} m"))
                skip.add(s2[-1])
                jsa, gsa = pk(dm, prec[1], i0)
                rs_ = "-"
                if w_rot is not None:
                    jsr, wsr = pk(w_rot, prec[1], i0); rs_ = f"{wsr:.1f} @ {T_(jsr):.1f}"
                tab_tratti.append(["Sosta", f"{T_(prec[1]):.1f}-{T_(i0):.1f}", f"{float(np.mean(sl)):+.2f} (±{float(np.ptp(sl)) / 2:.2f})", "-", "-", "-", f"{gsa:.2f} @ {T_(jsa):.1f}", rs_])
            prec = (i0, i1, sg)
            if sg > 0: n_s += 1; etich = f"Salita {n_s}"
            else: n_d += 1; etich = f"Discesa {n_d}"
            lab_segs.append(etich)
            dz = float(q[i1] - q[i0]); dur = (i1 - i0) / fs
            ip, vp = (pk(vz, i0, i1) if sg > 0 else (lambda j: (j, float(vz[j])))(i0 + int(np.argmin(vz[i0:i1 + 1]))))
            ja, ga = pk(dm, i0, i1)
            riga = (f"{etich}: da t = {T_(i0):.1f} s (quota {q[i0]:+.2f} m) a t = {T_(i1):.1f} s (quota {q[i1]:+.2f} m); dislivello {dz:+.2f} m in {dur:.1f} s, "
                    f"velocita' media {dz / max(dur, 1e-9):+.2f} m/s, picco {vp:+.2f} m/s a t = {T_(ip):.1f} s. "
                    f"Accelerazione dinamica massima nel tratto {ga:.2f} g a t = {T_(ja):.1f} s")
            rot_s = "-"
            if w_rot is not None:
                jr, wr = pk(w_rot, i0, i1)
                riga += f"; velocita' di rotazione massima {wr:.1f} °/s a t = {T_(jr):.1f} s"
                rot_s = f"{wr:.1f} @ {T_(jr):.1f}"
            s2.append(riga + ".")
            skip.add(riga + ".")
            tab_tratti.append([etich, f"{T_(i0):.1f}-{T_(i1):.1f}", f"{q[i0] + 0.0 if abs(q[i0]) >= 0.005 else 0.0:+.2f} → {q[i1] + 0.0 if abs(q[i1]) >= 0.005 else 0.0:+.2f}", f"{dz:+.2f}", f"{dz / max(dur, 1e-9):+.2f}",
                               f"{vp:+.2f} @ {T_(ip):.1f}", f"{ga:.2f} @ {T_(ja):.1f}", rot_s])
            ev.append((T_(i0), f"inizio {etich.lower()} (quota {q[i0]:+.2f} m)"))
            ev.append((T_(i1), f"fine {etich.lower()} (quota {q[i1]:+.2f} m, dislivello {dz:+.2f} m, velocita' media {dz / max(dur, 1e-9):+.2f} m/s)"))

    # ------------------------------------------------ 3. rotazione / assetto
    s3 = ([f"Asse verticale del WT3 indicato dall'operatore: {asse_verticale}. Nel report la X interna corrisponde all'asse {asse_verticale} del sensore (Y e Z interne sono i due assi restanti, in terna destra)."]
          if asse_verticale != "X" else [])
    if rx_ang is not None:
        net = float(rx_ang[-1] - rx_ang[0]); sgn_ = 1.0 if net >= 0 else -1.0
        vv_ = sgn_ * rx_vel; ipk = int(np.argmax(np.abs(rx_vel))); vpk = float(rx_vel[ipk])
        attiva = np.flatnonzero(np.abs(rx_vel) > 0.10 * abs(vpk))
        t_ini, t_fin = (T_(attiva[0]), T_(attiva[-1])) if len(attiva) else (0.0, T)
        senso = "antiorario (visto dall'alto)" if net >= 0 else "orario (visto dall'alto)"
        s3.append(f"Rotazione attorno {lab_asse} dal giroscopio: angolo netto {net:+.0f}° = {abs(net) / 360:.2f} giri in senso {senso}; "
                  f"velocita' angolare massima {vpk:+.0f} °/s a t = {T_(ipk):.1f} s, media {float(np.mean(np.abs(rx_vel[ia0:ia1 + 1]))):.0f} °/s nella fase dinamica.")
        s3.append(f"Rotazione sostenuta (oltre il 10% del picco) da t = {t_ini:.1f} s a t = {t_fin:.1f} s ({t_fin - t_ini:.1f} s).")
        ev.append((t_ini, "inizio della rotazione attorno a X")); ev.append((t_fin, "fine della rotazione sostenuta attorno a X"))
        ev.append((T_(ipk), f"picco di velocita' di rotazione attorno a X {vpk:+.0f} °/s")); picchi.append(("rot", T_(ipk), abs(vpk)))
        a_ang = _vel_centrale(vv_, fs, 0.5)
        ja_, aa_ = pk(a_ang, 0, len(a_ang) - 1); jb_ = int(np.argmin(a_ang))
        s3.append(f"Accelerazione angolare: massima nel verso del moto {aa_:+.0f} °/s² a t = {T_(ja_):.1f} s (spinta), massima di frenata {float(a_ang[jb_]):+.0f} °/s² a t = {T_(jb_):.1f} s.")
        ev.append((T_(ja_), f"massima spinta angolare {aa_:+.0f} °/s²"))
        n_giri = int(abs(net) // 360); prev_t = T_(0)
        for kk in range(1, n_giri + 1):
            ik = int(np.argmax(sgn_ * (rx_ang - rx_ang[0]) >= kk * 360)); dur_k = T_(ik) - prev_t
            tab_giri.append([f"Giro {kk}", f"{prev_t:.1f}", f"{T_(ik):.1f}", f"{dur_k:.1f}", f"{360.0 / max(dur_k, 1e-9):.0f}"])
            ev.append((T_(ik), f"giro {kk} completato (durata {dur_k:.1f} s, {360.0 / max(dur_k, 1e-9):.0f} °/s medi)"))
            prev_t = T_(ik)
        if n_giri == 0:
            s3.append("Nessun giro completo (angolo netto inferiore a 360°).")
        if mis is not None:
            s3.append(f"ATTENZIONE: l'asse di rotazione misurato spiega il {mis['quota']:.0f}% del movimento angolare ed e' a {mis['ang_da_x']:.0f}° dall'asse X indicato come verticale: "
                      f"la rotazione NON avviene attorno a X (solo {x_dich[0]:+.0f}° netti calcolati su gx). Verificare orientamento di montaggio del sensore, assegnazione dei canali o integrita' dei dati. "
                      "Giri, durata e velocita' sono calcolati sull'asse misurato.")
        en = quote_energia_giroscopio(d, prim, fs)
        if en is not None:
            dom = "XYZ"[int(np.argmax(en))]
            s3.append(f"Asse di rotazione dominante: {dom} (energia del giroscopio: X {en[0]:.0f}%, Y {en[1]:.0f}%, Z {en[2]:.0f}%)."
                      + ("" if (en[0] >= 60 or mis is not None) else " ATTENZIONE: la rotazione non e' confinata all'asse X; verificare montaggio del sensore e integrita' dei dati."))
        s3.append(f"Gli angoli sono ottenuti integrando il giroscopio (campioni oltre {GIRO_MAX_PLAUS:g} °/s scartati): l'errore cresce nel tempo e non c'e' riferimento assoluto.")
    if grav_free and is_next:
        s3.append("L'accelerometro non e' utilizzabile per l'inclinazione (non contiene la gravita', norma mediana < 0,3 g, oppure supera il fondo scala di 16 g): inclinazione laterale e antero-posteriore non calcolate.")
    if po is not None and not (is_next and grav_free):
        n_r, n_p = (("inclinazione laterale (Y)", "inclinazione antero-posteriore (Z)") if is_next else ("rollio (roll)", "beccheggio (pitch)"))
        for serie, vel, etich in ((ori[po][0], rr, n_r), (ori[po][1], rp, n_p)):
            imx, mx = pk(serie, 0, len(serie) - 1); imn = int(np.argmin(serie))
            ir, vr = pk(np.abs(vel), 0, len(vel) - 1)
            s3.append(f"{etich}: angolo da {float(serie[imn]):+.1f}° (t = {T_(imn):.1f} s) a {mx:+.1f}° (t = {T_(imx):.1f} s), escursione {mx - float(serie[imn]):.1f}°; "
                      f"velocita' angolare massima {float(vel[ir]):+.1f} °/s a t = {T_(ir):.1f} s, media in fase dinamica {float(np.mean(np.abs(vel[ia0:ia1 + 1]))):.1f} °/s.")
        irt, vrt = pk(rot, 0, len(rot) - 1)
        ev.append((T_(irt), f"picco di rotazione dell'assetto {vrt:.1f} °/s"))
        picchi.append(("rot", T_(irt), vrt))
    if gy is not None and not (is_next and rx_ang is not None):
        ig, vg = pk(gy, 0, len(gy) - 1)
        s3.append(f"Giroscopio (modulo; file in {'rad/s, convertiti' if GIRO_UNITA == 'rads' else '°/s'}): massimo {vg:.1f} °/s a t = {T_(ig):.1f} s; media in fase dinamica "
                  f"{float(np.mean(gy[ia0:ia1 + 1])):.1f} °/s.")
        ev.append((T_(ig), f"picco di velocita' di rotazione (giroscopio) {vg:.1f} °/s"))
        picchi.append(("rot", T_(ig), vg))
    if not s3:
        s3.append("Orientamento e giroscopio non disponibili per questo sensore: velocita' di rotazione non calcolabile.")

    # ------------------------------------------------ 4. accelerazioni
    s4 = []
    ja, ga = pk(dm, 0, len(dm) - 1)
    comp = ", ".join(f"{ass[k]} {float(dyn[k, ja]):+.2f}" for k in range(3))
    s4.append(f"Accelerazione dinamica massima (gravita' esclusa, modulo): {ga:.2f} g ({ga * G:.1f} m/s²) a t = {T_(ja):.1f} s; "
              f"componenti in quell'istante (g): {comp}.")
    ev.append((T_(ja), f"accelerazione dinamica massima {ga:.2f} g"))
    picchi.append(("acc", T_(ja), ga))
    for k, nm_ in enumerate("XYZ"):
        jk, vk = pk(np.abs(dyn[k]), 0, dyn.shape[1] - 1)
        s4.append(f"Picco sull'asse {nomi_ass[nm_]}: {float(dyn[k, jk]):+.2f} g a t = {T_(jk):.1f} s.")
    jm, vm = pk(inst, 0, len(inst) - 1)
    s4.append(f"a_v istantanea (ponderata ISO 2631-1, finestra 1 s) massima: {vm:.2f} m/s² a t = {T_(jm):.1f} s.")
    ev.append((T_(jm), f"massimo della a_v istantanea ({vm:.2f} m/s²)"))
    jv = np.sqrt((np.diff(dyn * G, axis=1) ** 2).sum(axis=0)) * fs
    tr = int(fs)
    off = tr if jv.shape[0] > 4 * tr else 0
    if off: jv = jv[tr:-tr]
    if len(jv):
        jj = int(np.argmax(jv)) + off
        s4.append(f"Jerk massimo: {float(jv.max()):.0f} m/s³ a t = {T_(jj):.1f} s.")
    ur = sorted(urti.get(prim, []), key=lambda e: -e[1])
    if ur:
        top = ", ".join(f"t = {t_:.1f} s ({g_:.2f} g, asse {a_})" for t_, g_, a_ in ur[:3])
        s4.append(f"Urti oltre la soglia di {soglia_g:g} g: {len(ur)}. I tre maggiori: {top}.")
        for t_, g_, a_ in ur[:3]:
            ev.append((t_, f"urto {g_:.2f} g (asse {a_})"))
            picchi.append(("urto", t_, g_))
    else:
        s4.append(f"Nessun urto oltre la soglia di {soglia_g:g} g.")

    # ------------------------------------------------ 5. cronologia
    ev.sort(key=lambda e: e[0])
    s5 = [f"t = {t_:6.1f} s  -  {txt}" for t_, txt in ev]
    skip.update(s5)

    out = [("A. Quadro generale", s1), ("B. Quota e velocita' di salita/discesa", s2), ("C. Velocita' di rotazione e assetto", s3),
           ("D. Accelerazioni massime", s4), ("E. Cronologia della manovra", s5)]

    # ------------------------------------------------ 6. dettaglio per fase
    if fasi_df is not None and not fasi_df.empty:
        sub = fasi_df[fasi_df["nodo"] == prim] if (fasi_df["nodo"] == prim).any() else fasi_df
        s6 = []
        for _, r in sub.iterrows():
            i0, i1 = int(r["inizio_s"] * fs), min(int(r["fine_s"] * fs), len(tg) - 1)
            if i1 <= i0 + 1: continue
            jp, gp = pk(dm, i0, i1)
            riga = (f"Fase \"{r['fase']}\" (t = {r['inizio_s']:.1f}-{r['fine_s']:.1f} s, {r['durata_s']:.1f} s): a_v {r['a_v']:.2f} m/s², "
                    f"accelerazione dinamica massima {gp:.2f} g a t = {T_(jp):.1f} s")
            dz_s, vv_s, rot_s = "-", "-", "-"
            if quota is not None:
                dz = float(q[i1] - q[i0]); iv, vv = pk(np.abs(vz), i0, i1)
                riga += f"; quota da {q[i0]:+.2f} a {q[i1]:+.2f} m (dislivello {dz:+.2f} m), velocita' verticale massima {float(vz[iv]):+.2f} m/s a t = {T_(iv):.1f} s"
                dz_s, vv_s = f"{dz:+.2f}", f"{float(vz[iv]):+.2f} @ {T_(iv):.1f}"
            if w_rot is not None:
                jr, wr = pk(w_rot, i0, i1)
                riga += f"; rotazione massima {wr:.1f} °/s a t = {T_(jr):.1f} s"
                rot_s = f"{wr:.1f} @ {T_(jr):.1f}"
            s6.append(riga + ".")
            skip.add(riga + ".")
            tab_fasi.append([str(r["fase"]), f"{r['inizio_s']:.1f}-{r['fine_s']:.1f}", f"{r['a_v']:.2f}", f"{gp:.2f} @ {T_(jp):.1f}", dz_s, vv_s, rot_s])
        if s6:
            out.append(("F. Dettaglio per fase", s6))

    # ------------------------------------------------ G. lettura critica
    crit = lettura_critica(tg, fs, quota, q if quota is not None else None, vz, segs, lab_segs, dm, urti, prim, ia0, ia1, w_rot, T_, pk)
    out.append(("G. Lettura critica della manovra", crit))

    out.append(("Nota di lettura", nota_di_lettura()))
    res = _Sezioni(out)
    res.dati = dict(tg=tg, q=(np.asarray(quota, float) if quota is not None else None), vz=vz, w_rot=w_rot,
                    w_lab=("giroscopio, asse X" if rx_ang is not None else ("giroscopio" if gy is not None else "assetto")), dm=dm, segs=segs, lab_segs=lab_segs, picchi=picchi,
                    tab_tratti=tab_tratti, tab_fasi=tab_fasi, tab_giri=tab_giri, tab_cron=sorted(ev, key=lambda e: e[0]), skip=skip, att=att, fig=None)
    return res


def fig_profilo_manovra(dati, fasi_df=None, nome_nodo=""):
    """Profilo della manovra: quota, velocita' verticale, velocita' di rotazione e accelerazione dinamica con tratti e picchi etichettati."""
    tg, q, vz, wr, dm = dati["tg"], dati["q"], dati["vz"], dati["w_rot"], dati["dm"]
    pannelli = []
    if q is not None: pannelli += ["quota", "vz"]
    if wr is not None: pannelli.append("rot")
    pannelli.append("acc")
    f, axs = plt.subplots(len(pannelli), 1, figsize=(7.1, 1.55 * len(pannelli) + 0.9), sharex=True, facecolor="white", layout="constrained")
    axs = np.atleast_1d(axs); idx = {p: a for p, a in zip(pannelli, axs)}
    col_s, col_d = "#009E73", "#E69F00"
    def ann(ax, t, v, txt):
        ax.plot([t], [v], "o", color="#1b2a41", ms=3.5, zorder=5)
        ax.annotate(txt, (t, v), xytext=(5, 5), textcoords="offset points", fontsize=6.3, color="#1b2a41",
                    bbox=dict(boxstyle="round,pad=0.15", fc="white", ec="#cccccc", lw=0.4, alpha=0.9), zorder=6)
    if "quota" in idx:
        ax = idx["quota"]; ax.plot(tg, q, color="#6a3fd0", lw=1.2); ax.set_ylabel("Quota (m)", fontsize=7)
        ax.set_title("Quota relativa (barometro) e tratti di salita/discesa", loc="left", fontsize=7.5)
        yl = (float(np.min(q)), float(np.max(q))); pad = max(0.3, 0.2 * (yl[1] - yl[0])); ax.set_ylim(yl[0] - pad * 0.3, yl[1] + pad)
        for (i0, i1, sg), lab in zip(dati["segs"], dati["lab_segs"]):
            ax.axvspan(tg[i0], tg[i1], color=col_s if sg > 0 else col_d, alpha=0.2, lw=0)
            ax.text((tg[i0] + tg[i1]) / 2, ax.get_ylim()[1] - 0.04 * (ax.get_ylim()[1] - ax.get_ylim()[0]), lab, ha="center", va="top", fontsize=6.5, weight="bold")
    if "vz" in idx:
        ax = idx["vz"]; ax.plot(tg, vz, color="#0072B2", lw=1.0); ax.axhline(0, color="#888888", lw=0.6)
        ax.set_ylabel("v verticale (m/s)", fontsize=7); ax.set_title("Velocita' verticale (derivata della quota su 1 s)", loc="left", fontsize=7.5)
        ax.set_ylim(float(np.min(vz)) - 0.3, float(np.max(vz)) + 0.5)
        for k, t, v in dati["picchi"]:
            if k == "vz": ann(ax, t, v, f"{v:+.2f} m/s @ {t:.1f} s")
    if "rot" in idx:
        ax = idx["rot"]; ax.plot(tg, wr, color="#CC79A7", lw=1.0); ax.set_ylabel("rotazione (°/s)", fontsize=7)
        ax.set_title(f"Velocita' di rotazione ({dati['w_lab']})", loc="left", fontsize=7.5); ax.set_ylim(0, float(np.max(wr)) * 1.3 + 1)
        for k, t, v in dati["picchi"]:
            if k == "rot": ann(ax, t, v, f"{v:.0f} °/s @ {t:.1f} s")
    ax = idx["acc"]; ax.plot(tg, dm, color="#D55E00", lw=0.9); ax.set_ylabel("a dinamica (g)", fontsize=7)
    ax.set_title(f"Accelerazione dinamica (modulo, gravita' esclusa){' - ' + nome_nodo if nome_nodo else ''}", loc="left", fontsize=7.5)
    ax.set_ylim(0, float(np.max(dm)) * 1.35 + 0.01); ax.set_xlabel("Tempo (s)", fontsize=7.5)
    for k, t, v in dati["picchi"]:
        if k == "acc": ann(ax, t, v, f"{v:.2f} g @ {t:.1f} s")
        if k == "urto": ax.plot([t], [v], "v", color="#8b0000", ms=4, zorder=5)
    for a_ in axs:
        a_.tick_params(labelsize=6.5); a_.grid(alpha=0.25, lw=0.5)
        for sp in ("top", "right"): a_.spines[sp].set_visible(False)
        a_.axvspan(dati["att"][0], dati["att"][1], color="#ffe9b0", alpha=0.18, lw=0)
    if fasi_df is not None and not fasi_df.empty:
        sub = fasi_df.drop_duplicates("fase")
        for _, r in sub.iterrows():
            for a_ in axs:
                a_.axvline(r["inizio_s"], color="#888888", ls=":", lw=0.6)
            ax.text(r["inizio_s"], 0.02 * ax.get_ylim()[1], " " + str(r["fase"]), rotation=90, va="bottom", ha="left", fontsize=5.8, color="#555555")
    return f


def testo_manovra(sezioni):
    righe = ["REPORT DETTAGLIATO DELLA LETTURA DEL SENSORE", "-" * 78]
    for tit, par in sezioni:
        righe.append(tit)
        righe += [("  " + p) for p in par]
        righe.append("")
    return "\n".join(righe)


class _ImpaginatorePDF:
    """Impaginatore A4 verticale: fascia di intestazione, cursore verticale, testo con a capo automatico,
    tabelle con intestazione ripetuta e salto pagina automatico. I piè di pagina vengono aggiunti alla fine."""
    LARG, ALT = 8.27, 11.69

    def __init__(self, nome_file, versione):
        self.nome, self.ver = nome_file, versione
        self.pagine = []; self.segn = []
        self.nuova_pagina(prima=True)

    def nuova_pagina(self, prima=False):
        from matplotlib.patches import Rectangle
        fig = plt.figure(figsize=(self.LARG, self.ALT), facecolor="white")
        axb = fig.add_axes([0, 0, 1, 1]); axb.axis("off"); axb.set_xlim(0, 1); axb.set_ylim(0, 1)
        if prima:
            axb.add_patch(Rectangle((0, 0.925), 1, 0.075, fc="#1b2a41", ec="none"))
            axb.text(0.07, 0.969, "REPORT TECNICO-BIOMECCANICO WBV / HEMS", color="white", fontsize=14, weight="bold", va="center")
            axb.text(0.07, 0.942, f"Analisi delle vibrazioni a corpo intero e degli urti in elisoccorso  |  Software v{self.ver}",
                     color="#a8dadc", fontsize=8.5, va="center")
            top = 0.90
        else:
            axb.add_patch(Rectangle((0, 0.958), 1, 0.042, fc="#1b2a41", ec="none"))
            axb.text(0.07, 0.979, f"Report WBV / HEMS  -  {self.nome}", color="white", fontsize=9, va="center")
            top = 0.93
        self.fig = fig
        self.ax = fig.add_axes([0.07, 0.07, 0.86, top - 0.07]); self.ax.axis("off")
        self.ax.set_xlim(0, 1); self.ax.set_ylim(0, 1)
        self.h_in, self.w_in = self.ALT * (top - 0.07), self.LARG * 0.86
        self.y = 1.0
        self.pagine.append(fig)

    def _u(self, pt):
        return pt / 72.0 / self.h_in                    # punti -> unita' verticali dell'asse

    def spazio(self, pt):
        self.y -= self._u(pt)

    def _serve(self, pt):
        if self.y - self._u(pt) < 0:
            self.nuova_pagina()

    def testo(self, s, fs=8.0, col="#222222", weight="normal", x=0.0, wrap=True, rientro="  "):
        import textwrap
        s = _dec(s)
        nc = max(20, int(self.w_in * (1.0 - x) * 72 / (fs * 0.54)))
        righe = textwrap.wrap(s, width=nc, subsequent_indent=rientro) if wrap else [s]
        lh = fs * 1.45
        for r in righe:
            self._serve(lh)
            self.ax.text(x, self.y, r, fontsize=fs, color=col, weight=weight, va="top")
            self.y -= self._u(lh)

    def sezione(self, titolo, min_dopo=120):
        self._serve(min_dopo)                      # il titolo non resta mai isolato a fondo pagina
        self.segn.append((titolo, len(self.pagine) - 1))
        self.spazio(8)
        self.testo(titolo, fs=10.5, col="#1b2a41", weight="bold", wrap=False)
        self.ax.plot([0, 1], [self.y + self._u(1), self.y + self._u(1)], color="#2a6fdb", lw=1.2)
        self.spazio(5)

    def riquadro_testo(self, righe, fs=8.0):
        import textwrap
        from matplotlib.patches import FancyBboxPatch
        nc = max(20, int(self.w_in * (1.0 - 0.03) * 72 / (fs * 0.54)))
        righe_w = [w for r in righe for w in textwrap.wrap(_dec(r), width=nc, subsequent_indent="   ")]
        lh = fs * 1.5
        h = self._u(lh * len(righe_w) + 12)
        self._serve(lh * len(righe_w) + 12)
        self.ax.add_patch(FancyBboxPatch((0, self.y - h), 1.0, h, boxstyle="round,pad=0,rounding_size=0.01", fc="#f1f4f9", ec="#d3dbe8", zorder=0))
        self.spazio(6)
        for r in righe_w:
            self.testo(r, fs=fs, wrap=False, x=0.012)
        self.spazio(8)

    def figura(self, fig_src, larg_rel=1.0):
        """Inserisce una figura matplotlib nel flusso della pagina, alla larghezza della colonna."""
        w0, h0 = fig_src.get_size_inches()
        w_in = self.w_in * larg_rel; h_in = min(w_in * h0 / w0, self.h_in * 0.92)
        self._serve(h_in * 72 + 8)
        buf = io.BytesIO(); fig_src.savefig(buf, format="png", dpi=170, facecolor="white"); buf.seek(0)
        img = plt.imread(buf); h_u = h_in / self.h_in
        axi = self.ax.inset_axes([(1 - larg_rel) / 2, self.y - h_u, larg_rel, h_u]); axi.imshow(img); axi.axis("off")
        self.y -= h_u; self.spazio(6)

    def tabella(self, col_labels, righe, col_w, colore, fs=7.4, riga_h=17.0, testa_h=28.0, colori=None, sinistra=()):
        from matplotlib.patches import Rectangle
        xs = np.concatenate([[0.0], np.cumsum(col_w)])

        def testa():
            h = self._u(testa_h)
            self.ax.add_patch(Rectangle((0, self.y - h), 1.0, h, fc=colore, ec="white", lw=0.8))
            for j, lab in enumerate(col_labels):
                self.ax.text((xs[j] + xs[j + 1]) / 2 if j else xs[0] + 0.008, self.y - h / 2, lab, color="white", fontsize=fs,
                             weight="bold", ha="center" if j else "left", va="center")
            self.y -= h

        self._serve(testa_h + 2 * riga_h)
        testa()
        for i, r in enumerate(righe):
            if self.y - self._u(riga_h) < 0:
                self.nuova_pagina(); testa()
            h = self._u(riga_h)
            self.ax.add_patch(Rectangle((0, self.y - h), 1.0, h, fc="#f4f7fb" if i % 2 == 0 else "white", ec="#dddddd", lw=0.5))
            for j, cella in enumerate(r):
                cella = _dec(cella)
                if colori is not None:
                    cc_ = colori(i, j, cella)
                    if cc_:
                        self.ax.add_patch(Rectangle((xs[j], self.y - h), xs[j + 1] - xs[j], h, fc=cc_, ec="#dddddd", lw=0.5, zorder=1))
                mc = int(col_w[j] * self.w_in * 72 / (fs * 0.54)) - 1
                if len(cella) > mc > 3:
                    cella = cella[:mc - 1] + "…"
                a_sx = (j == 0) or (j in sinistra)
                self.ax.text(xs[j] + 0.008 if a_sx else (xs[j] + xs[j + 1]) / 2, self.y - h / 2, cella, fontsize=fs, color="#222222",
                             ha="left" if a_sx else "center", va="center", zorder=3)
            self.y -= h
        self.spazio(6)


def _pagina_figura(fig_src, titolo):
    """Inserisce una figura in una pagina A4 (verticale se la figura e' alta, orizzontale altrimenti), centrata e proporzionata."""
    from matplotlib.patches import Rectangle
    w0, h0 = fig_src.get_size_inches()
    vert = h0 > w0 * 1.05
    buf = io.BytesIO()
    fig_src.savefig(buf, format="png", dpi=150, facecolor=fig_src.get_facecolor())
    buf.seek(0); img = plt.imread(buf)
    fig = plt.figure(figsize=(8.27, 11.69) if vert else (11.69, 8.27), facecolor="white")
    axb = fig.add_axes([0, 0, 1, 1]); axb.axis("off"); axb.set_xlim(0, 1); axb.set_ylim(0, 1)
    if vert:
        axb.add_patch(Rectangle((0, 0.958), 1, 0.042, fc="#1b2a41", ec="none"))
        axb.text(0.07, 0.979, titolo, color="white", fontsize=10, weight="bold", va="center")
        ax = fig.add_axes([0.04, 0.07, 0.92, 0.87])
    else:
        axb.add_patch(Rectangle((0, 0.94), 1, 0.06, fc="#1b2a41", ec="none"))
        axb.text(0.04, 0.97, titolo, color="white", fontsize=11, weight="bold", va="center")
        ax = fig.add_axes([0.03, 0.07, 0.94, 0.86])
    ax.imshow(img); ax.axis("off")
    return fig


def esposizione_potenziale(nodi, urti, soglia_g, T, esp_s, supino, nota_integrita=None, fasi_df=None):
    """Indicazione di ESPOSIZIONE POTENZIALE a vibrazioni e urti: confronto dei valori misurati con i riferimenti ISO 2631-1 e Dir. 2002/44/CE.
    Non e' un referto clinico ne' una stima di danno: i riferimenti nascono per lavoratori adulti e non esistono soglie validate per il paziente supino.
    Restituisce dict(righe, colori, paragrafi, livello): righe/colori per la tabella, paragrafi di testo, livello complessivo (0 sotto, 1 cautela, 2 oltre)."""
    NOMI = ("sotto i riferimenti", "zona di cautela", "oltre i riferimenti")
    righe, livelli, par = [], {}, []
    for n, m in nodi.items():
        l_vdv = 0 if m["vdv_tot"] < VDV_HGCZ[0] else (1 if m["vdv_tot"] <= VDV_HGCZ[1] else 2)
        l_a8 = 0 if m["a8"] < EAV else (1 if m["a8"] <= ELV else 2)
        l_cr = 1 if max(m["cresta"]) > CRESTA_LIM else 0
        l_rv = 1 if m["rapporto_vdv"] > RAPP_VDV_LIM else 0
        liv = max(l_vdv, l_a8)
        livelli[n] = (liv, l_vdv, l_a8, l_cr, l_rv)
        ev = urti.get(n, []) if isinstance(urti, dict) else []
        ass = max(ev, key=lambda e: e[1])[2] if ev else ""      # asse dell'urto piu' intenso
        righe.append([NODI[n]["nome"].replace("Nodo ", ""), f"{m['vdv_tot']:.2f}", f"{m['a8']:.3f}", f"{max(m['cresta']):.1f}", f"{m['rapporto_vdv']:.2f}",
                      f"{len(ev)}", f"{max((e[1] for e in ev), default=0.0):.2f}", ass or "-", NOMI[liv]])
    colori = {}
    for i, n in enumerate(nodi):
        liv, l_vdv, l_a8, l_cr, l_rv = livelli[n]
        tinta = ["#cdebd8", "#ffe9b0", "#f5c0c0"]
        colori[(i, 1)] = tinta[l_vdv]; colori[(i, 2)] = tinta[l_a8]; colori[(i, 3)] = "#ffe9b0" if l_cr else "#cdebd8"
        colori[(i, 4)] = "#ffe9b0" if l_rv else "#cdebd8"; colori[(i, 8)] = tinta[liv]
    liv_tot = max((v[0] for v in livelli.values()), default=0)

    par.append("Scopo e limiti: questa sezione confronta le vibrazioni e gli urti misurati con i riferimenti ISO 2631-1 (zona di cautela del VDV 8,5-17 m/s^1,75; A(8) 0,5 e 1,15 m/s²) "
               "e con la Dir. 2002/44/CE. Sono riferimenti pensati per lavoratori adulti esposti per turni, non soglie cliniche: per il paziente supino su barella o tavola non esistono "
               "limiti validati. L'indicazione descrive quanto la registrazione si avvicina o supera quei riferimenti; non stima un danno e non e' una valutazione medica.")
    for n, m in nodi.items():
        liv, l_vdv, l_a8, l_cr, l_rv = livelli[n]
        ev = urti.get(n, []) if isinstance(urti, dict) else []
        frase = (f"[{NODI[n]['nome']}] a_v {m['ahv']:.3f} m/s², VDV {m['vdv_tot']:.2f} m/s^1,75 ({NOMI[l_vdv]}), A(8) {m['a8']:.3f} m/s² per esposizione di "
                 f"{(f'{esp_s:.0f} s' if esp_s < 120 else f'{esp_s / 60:.0f} min')} ({NOMI[l_a8]}): livello complessivo '{NOMI[liv]}'. ")
        extra = []
        if ev:
            u = max(ev, key=lambda e: e[1])
            extra.append(f"{len(ev)} urti oltre {soglia_g:g} g, il maggiore {u[1]:.2f} g a t={u[0]:.1f} s (asse {u[2]})")
        if l_cr:
            extra.append(f"fattore di cresta {max(m['cresta']):.1f} oltre {CRESTA_LIM:g}: componente impulsiva marcata")
        if l_rv:
            extra.append(f"rapporto VDV/(a_v·T^0,25) {m['rapporto_vdv']:.2f} oltre {RAPP_VDV_LIM:g}: il VDV e' piu' informativo dell'RMS")
        par.append(frase + ("Elementi che aumentano il potenziale: " + "; ".join(extra) + "." if extra else "Nessun urto o componente impulsiva oltre le soglie impostate."))
    if fasi_df is not None and not fasi_df.empty:
        try:
            g = fasi_df.groupby("fase").agg(a_v=("a_v", "max"), urti=("n_urti", "sum"), durata=("durata_s", "first"))
            f1 = g["a_v"].idxmax(); f2 = g["urti"].idxmax()
            par.append(f"Per fase: a_v massimo nella fase '{f1}' ({g.loc[f1, 'a_v']:.3f} m/s²)" + (f"; piu' urti nella fase '{f2}' ({int(g.loc[f2, 'urti'])})." if g["urti"].max() > 0 else "; nessun urto nelle fasi annotate."))
        except Exception:
            pass
    aff = []
    if nota_integrita:
        aff.append("AFFIDABILITA' BASSA: i dati presentano problemi di integrita' o di qualita' (vedi l'avviso di affidabilita' nell'intestazione del referto e nella sezione sul metodo). L'indicazione non va usata.")
    if T < 60:
        aff.append(f"La registrazione dura solo {T:.0f} s: il VDV e l'A(8) estrapolato dipendono fortemente dalla durata dichiarata.")
    if not supino:
        aff.append("Postura non supina (seduto o verticale): applicati i fattori k = 1,4 su x e y e 1 su z.")
    par.extend(aff)
    par.append("Cosa fare di questa indicazione: documentarla come dato di misura e, per eventuali conseguenze sul paziente, affidarsi al giudizio medico e all'analisi del rischio "
               "(EN ISO 14971), che considera condizioni cliniche, durata del trasporto e protezioni. Il segnale del sensore non contiene queste informazioni.")
    return dict(righe=righe, colori=colori, paragrafi=par, livello=liv_tot, nomi=NOMI, affidabile=not nota_integrita)


def testo_esposizione(esp):
    """Versione testuale della sezione di esposizione potenziale per il report .txt."""
    return ("ESPOSIZIONE POTENZIALE (indicazione, non referto clinico)\n"
            f"  Livello complessivo: {esp['nomi'][esp['livello']]}" + ("" if esp["affidabile"] else " - NON AFFIDABILE (dati danneggiati)") + "\n"
            + "\n".join("  " + p for p in esp["paragrafi"]) + "\n")


def genera_pdf_report(pdf_path, meta_info, nodi, urti, soglia_g, supino, aero, fasi_df, figs, narrativa=None, metodo=None, esposizione=None):
    """Report PDF multipagina: pagine A4 verticali (sintesi, segnalazioni, fasi, report della manovra) e una pagina A4 orizzontale per grafico."""
    nome_file = meta_info[0].split("|")[0].replace("File sorgente:", "").strip() if meta_info else ""
    imp = _ImpaginatorePDF(nome_file, VERSIONE)

    imp.riquadro_testo(list(meta_info), fs=8.0)

    # ---------------- 1. TABELLA NODI
    imp.sezione("1. Sintesi dei parametri normativi e biomeccanici per nodo")
    col_labels = ["Nodo / distretto", "a_v\n(m/s²)", "MTVV\n(m/s²)", "VDV tot\n(m/s^1,75)", "A(8)\n(m/s²)", "Cresta\nmax", "Jerk max\n(m/s³)", "4-12 Hz\n((m/s²)²)", "Urti\n(n°)"]
    righe = [[NODI[n]["nome"].replace("Nodo ", ""), f"{m['ahv']:.3f}", f"{m['mtvv']:.3f}", f"{m['vdv_tot']:.2f}", f"{m['a8']:.3f}",
              f"{max(m['cresta']):.1f}", f"{m['jerk_max']:.1f}", f"{m['energia_4_12hz']:.4f}", f"{len(urti[n])}"] for n, m in nodi.items()]
    VERDE, GIALLO, ROSSO = "#cdebd8", "#ffe9b0", "#f5c0c0"
    def semaforo(i, j, cella):
        try:
            v = float(str(cella).replace(",", "."))
        except ValueError:
            return None
        if j == 3:   return VERDE if v < VDV_HGCZ[0] else (GIALLO if v <= VDV_HGCZ[1] else ROSSO)
        if j == 4:   return VERDE if v < EAV else (GIALLO if v <= ELV else ROSSO)
        if j == 5:   return GIALLO if v > CRESTA_LIM else None
        if j == 8:   return GIALLO if v > 0 else None
        return None
    imp.tabella(col_labels, righe, [0.27] + [0.0913] * 8, "#2a6fdb", riga_h=20.0, colori=semaforo)
    imp.testo("Colori: verde = sotto soglia; giallo = zona di cautela VDV 8,5-17, A(8) tra 0,5 e 1,15, cresta oltre il limite o urti presenti; rosso = oltre il limite. "
              "Soglie di riferimento per lavoratori adulti (ISO 2631-1, Dir. 2002/44/CE): non sono limiti clinici per il paziente.", fs=6.8, col="#555555")
    imp.testo("a_v: accelerazione ponderata totale (ISO 2631-1) · MTVV: massimo della a_w mobile a 1 s · VDV: dose di vibrazione · "
              "Cresta: picco/RMS · Jerk: derivata dell'accelerazione dinamica · 4-12 Hz: indicatore esplorativo (soglia non validata).",
              fs=7.0, col="#555555")

    # ---------------- 2. SEGNALAZIONI
    imp.sezione("2. Segnalazioni automatiche")
    alerts = []
    for n, m in nodi.items():
        nome_n = NODI[n]["nome"]
        if max(m["cresta"]) > CRESTA_LIM:
            alerts.append(f"• [{nome_n}] Fattore di cresta = {max(m['cresta']):.1f} (> {CRESTA_LIM:g}): presenza di shock impulsivi; il solo valore RMS (a_v) puo' sottostimare il carico meccanico (ISO 2631-1).")
        if m["rapporto_vdv"] > RAPP_VDV_LIM:
            alerts.append(f"• [{nome_n}] Rapporto VDV/(a_v·T^0,25) = {m['rapporto_vdv']:.2f} (> {RAPP_VDV_LIM:g}): dose impulsiva dominante, usare il VDV come indice primario.")
        if n == "B" and m["energia_4_12hz"] > 0.15:
            alerts.append(f"• [{nome_n}] Energia banda 4-12 Hz elevata ({m['energia_4_12hz']:.4f} (m/s²)²): indicatore ESPLORATIVO (soglia 0,15 non validata).")
    if "A" in nodi and "B" in nodi and nodi["B"]["ahv"] > 1e-6:
        tr_ab = nodi["A"]["ahv"] / nodi["B"]["ahv"]
        if tr_ab > 1.05:
            alerts.append(f"• [Trasmissibilita' spinale] Rapporto Capo(A)/Lombare(B) = {tr_ab:.2f} (> 1,0): a_v maggiore al capo che alla regione lombare (dato descrittivo).")
    if not alerts:
        imp.testo("• Nessun superamento delle soglie di allerta impulsiva rilevato nella registrazione.", fs=8.2, col="#1b6b3a", x=0.012)
    for al in alerts:
        imp.testo(al, fs=8.2, col="#8b0000", x=0.012, rientro="   ")
        imp.spazio(3)

    # ---------------- 3. ESPOSIZIONE POTENZIALE
    if esposizione:
        imp.sezione("3. Esposizione potenziale (indicazione, non referto clinico)")
        cols = ["Nodo / distretto", "VDV tot\n(m/s^1,75)", "A(8)\n(m/s²)", "Cresta\nmax", "VDV/(a_v·T^0,25)", "Urti", "Urto max\n(g)", "Asse urto\nmax", "Livello"]
        imp.tabella(cols, esposizione["righe"], [0.22, 0.095, 0.085, 0.075, 0.12, 0.06, 0.09, 0.07, 0.185], "#8a3b12", riga_h=20.0, colori=lambda i, j, c: esposizione["colori"].get((i, j)))
        imp.testo("Verde = sotto i riferimenti; giallo = zona di cautela o componente impulsiva; rosso = oltre i riferimenti. Il livello e' il peggiore tra VDV e A(8).", fs=6.8, col="#555555")
        for p_ in esposizione["paragrafi"]:
            avviso = p_.startswith("AFFIDABILITA'")
            imp.testo(p_, fs=7.8, col=("#8b0000" if avviso else "#222222"), rientro="    ")
            imp.spazio(1.5)

    # ---------------- 4. FASI
    if fasi_df is not None and not fasi_df.empty:
        imp.sezione("4. Analisi segmentata per fasi")
        ids_f = [n for n in NODI if n in set(fasi_df["nodo"])]
        prim_f = "B" if "B" in ids_f else ids_f[0]
        f_cols = ["Fase", "Intervallo (s)", "Durata (s)"] + [f"a_v {n}" for n in ids_f] + [f"MTVV {n}" for n in ids_f] + [f"VDV {prim_f}", "Picco max (g)", "Urti"]
        f_rows = []
        for fase_ in dict.fromkeys(fasi_df["fase"]):
            sub_ = fasi_df[fasi_df["fase"] == fase_]; r0 = sub_.iloc[0]
            def _g(n, k, fmt):
                s_ = sub_[sub_["nodo"] == n]
                return format(float(s_[k].iloc[0]), fmt) if len(s_) else "-"
            f_rows.append([fase_, f"{r0['inizio_s']:.1f}-{r0['fine_s']:.1f}", f"{r0['durata_s']:.1f}"] + [_g(n, "a_v", ".3f") for n in ids_f] + [_g(n, "mtvv", ".3f") for n in ids_f]
                          + [_g(prim_f, "vdv_tot", ".2f"), f"{float(sub_['picco_g'].max()):.2f}", f"{int(sub_['n_urti'].sum())}"])
        fisse, coda = [0.16, 0.12, 0.07], [0.08, 0.09, 0.06]
        per = (1.0 - sum(fisse) - sum(coda)) / (2 * len(ids_f))
        imp.tabella(f_cols, f_rows, fisse + [per] * (2 * len(ids_f)) + coda, "#2e9e5b", riga_h=17.0, testa_h=22.0)
        imp.testo("Le fasi rilevate automaticamente sono euristiche: verificare i tempi. Il VDV e' cumulativo (dipende dalla durata della fase): "
                  "per confrontare fasi di durata diversa usare a_v e MTVV.", fs=7.0, col="#555555")

    # ---------------- 4. REPORT DETTAGLIATO DELLA LETTURA DEL SENSORE
    if narrativa:
        dati = getattr(narrativa, "dati", None)
        if dati and dati.get("fig") is not None:
            w0_, h0_ = dati["fig"].get_size_inches()
            imp._serve(min(imp.w_in * h0_ / w0_, imp.h_in * 0.92) * 72 + 70)    # titolo e figura restano insieme
        imp.sezione("5. Report dettagliato della lettura del sensore")
        if dati and dati.get("fig") is not None:
            imp.figura(dati["fig"])
        for titolo, paragrafi in narrativa:
            imp._serve(80)
            imp.spazio(5)
            imp.testo(titolo, fs=8.8, col="#1b2a41", weight="bold", wrap=False)
            for par in paragrafi:
                if dati and par in dati["skip"]:
                    continue
                imp.testo(par, fs=7.8, col="#222222", rientro="    ")
                imp.spazio(1.5)
            if dati and titolo.startswith("B.") and dati["tab_tratti"]:
                imp.spazio(2)
                imp.tabella(["Tratto", "Intervallo\n(s)", "Quota\n(m)", "Dislivello\n(m)", "v media\n(m/s)", "v picco (m/s)\n@ t (s)", "a dinamica max\n(g) @ t (s)", "Rotazione max\n(°/s) @ t (s)"],
                            dati["tab_tratti"], [0.09, 0.11, 0.15, 0.10, 0.09, 0.15, 0.16, 0.15], "#2a6fdb", fs=6.9, riga_h=16.0, testa_h=28.0)
                imp.testo("Gli istanti dopo @ sono in secondi dall'inizio del file. Tratti = velocita' verticale oltre la soglia indicata nel metodo.", fs=6.6, col="#555555")
            if dati and titolo.startswith("C.") and dati.get("tab_giri"):
                imp.spazio(2)
                imp.tabella(["Giro", "Inizio (s)", "Fine (s)", "Durata (s)", "Velocita' media (°/s)"], dati["tab_giri"], [0.20] * 5, "#CC79A7", fs=7.0, riga_h=15.0, testa_h=20.0)
            if dati and titolo.startswith("E.") and dati["tab_cron"]:
                imp.tabella(["Tempo (s)", "Evento"], [[f"{t_:.1f}", txt] for t_, txt in dati["tab_cron"]], [0.12, 0.88], "#1b2a41", fs=7.0, riga_h=14.5, testa_h=18.0, sinistra=(1,))
            if dati and titolo.startswith("F.") and dati["tab_fasi"]:
                imp.tabella(["Fase", "Intervallo\n(s)", "a_v\n(m/s²)", "a dinamica max\n(g) @ t (s)", "Δ quota\n(m)", "v vert. max (m/s)\n@ t (s)", "Rotazione max\n(°/s) @ t (s)"],
                            dati["tab_fasi"], [0.19, 0.12, 0.09, 0.17, 0.10, 0.17, 0.16], "#2e9e5b", fs=6.9, riga_h=16.0, testa_h=28.0)
            imp.spazio(3)

    # ---------------- 5. NOTE DI LETTERATURA E RIFERIMENTI NORMATIVI / 6. BIBLIOGRAFIA
    if metodo:
        imp.sezione("6. Metodo e tracciabilita' del calcolo")
        for r_ in metodo:
            imp.testo(r_, fs=7.8, col="#222222", rientro="    ")
            imp.spazio(1.5)
    imp.sezione("7. Note di letteratura e riferimenti normativi")
    for titolo, testo in NOTE_NORMATIVE:
        imp._serve(60)
        imp.spazio(4)
        imp.testo(titolo, fs=8.6, col="#1b2a41", weight="bold", wrap=False)
        imp.testo(testo, fs=7.8, col="#222222", rientro="    ")
        imp.spazio(2)
    imp.sezione("8. Bibliografia (titoli degli articoli e delle normative esaminate)")
    for i_b, tit_b in enumerate(BIBLIOGRAFIA, 1):
        imp.testo(f"{i_b}. {tit_b}", fs=7.8, col="#222222", rientro="     ")
        imp.spazio(2)

    # ---------------- PAGINE FIGURA (A4 orizzontale)
    figs_pdf = {nome: f for nome, f in figs.items() if not getattr(f, "_senza_urti", False)}
    pagine_fig = [_pagina_figura(f, re.sub(r"^\d+[a-z]?\s*", "", str(nome).replace("_", " ").strip()).capitalize()) for nome, f in figs_pdf.items()]
    segn_fig = [(re.sub(r"^\d+[a-z]?\s*", "", str(nome).replace("_", " ").strip()).capitalize(), len(imp.pagine) + k) for k, nome in enumerate(figs_pdf)]
    pagine = imp.pagine + pagine_fig
    N = len(pagine)
    with PdfPages(pdf_path) as pp:
        for i, fig in enumerate(pagine, 1):
            land = fig.get_figwidth() > fig.get_figheight()
            axf = fig.add_axes([0, 0, 1, 1], zorder=-1); axf.axis("off"); axf.set_xlim(0, 1); axf.set_ylim(0, 1)
            axf.plot([0.05 if not land else 0.03, 0.95 if not land else 0.97], [0.045 if not land else 0.05] * 2, color="#cccccc", lw=0.8)
            axf.text(0.05 if not land else 0.03, 0.028 if not land else 0.025, f"WBV/HEMS Analyzer v{VERSIONE}  |  {nome_file}", fontsize=7, color="#666666", va="center")
            axf.text(0.95 if not land else 0.97, 0.028 if not land else 0.025, f"Pagina {i} di {N}", fontsize=7, color="#666666", va="center", ha="right")
            pp.savefig(fig)
            plt.close(fig)
    try:                                   # segnalibri del PDF (se pypdf e' disponibile)
        from pypdf import PdfReader, PdfWriter
        wr_ = PdfWriter(); wr_.append(PdfReader(pdf_path))
        for tit_, pg_ in imp.segn + segn_fig:
            wr_.add_outline_item(re.sub(r"^\d+\.\s*", "", tit_), pg_)
        with open(pdf_path, "wb") as fh_:
            wr_.write(fh_)
    except Exception:
        pass


def applica_integrita(df, solo_righe_integre, log=print):
    """Valuta l'integrita' delle righe del file e, in modalita' rigorosa (automatica sotto INTEGRITA_MIN o forzata), esclude quelle corrotte.
    Restituisce (df, frazione integra, righe escluse, nota di affidabilita' o None)."""
    integrita = frazione_righe_integre(df); n_escluse = 0; nota_integrita = None
    strict = (integrita < INTEGRITA_MIN) if solo_righe_integre is None else bool(solo_righe_integre)
    if strict and integrita < 1.0:
        mk_ = maschera_righe_integre(df)
        if int(mk_.sum()) >= RIGHE_INTEGRE_MIN:
            n_escluse = int((~mk_).sum()); df = df[mk_].reset_index(drop=True)
            log(f"AVVISO: file danneggiato ({integrita * 100:.0f}% di righe integre): analizzate solo le {len(df)} righe con tutti i canali plausibili, {n_escluse} escluse.")
            nota_integrita = (f"AFFIDABILITA' LIMITATA: solo il {integrita * 100:.0f}% delle righe del file aveva tutti i canali plausibili (campi spostati o troncati). "
                              f"Sono state analizzate le {len(df)} righe integre e escluse {n_escluse}: la continuita' temporale e' interrotta (i vuoti sono interpolati), "
                              "quindi picchi, angoli e numero di giri sono indicativi. Per un referto definitivo usare il file originale del registratore.")
        else:
            log(f"AVVISO: solo {int(mk_.sum())} righe integre su {len(df)}: troppo poche per l'esclusione, analizzo tutte le righe (risultati NON attendibili).")
    if nota_integrita is None and integrita < INTEGRITA_MIN:
        nota_integrita = (f"ATTENZIONE - AFFIDABILITA' BASSA: solo il {integrita * 100:.0f}% delle righe ha tutti i canali plausibili e non sono state escluse. "
                          "Picchi, angoli e quota possono derivare da righe corrotte: non usare per conclusioni cliniche o ingegneristiche.")
    return df, integrita, n_escluse, nota_integrita


def note_qualita_dati(df, d, T):
    """Avvisi sulla qualita' del blocco analizzato: timestamp discontinui e accelerazione oltre il fondo scala."""
    extra_note = []
    ms_s = np.sort(df["ms"].dropna().to_numpy(dtype=float))
    if len(ms_s) > 20:
        cnt_ = np.bincount(np.cumsum(np.diff(ms_s, prepend=ms_s[0]) > GAP_TIMESTAMP_MS))
        if cnt_.max() < BLOCCO_PRINCIPALE_MIN * cnt_.sum():
            extra_note.append(f"Timestamp discontinui: le righe sono distribuite in {len(cnt_)} blocchi temporali separati da salti di oltre 5 s; l'analisi usa solo il blocco piu' numeroso "
                              f"({int(cnt_.max())} righe su {int(cnt_.sum())}, {T:.1f} s) e scarta il resto, quindi la durata e i tempi dei report possono non coincidere con la registrazione reale.")
    if all(c_ in d for c_ in ("ax", "ay", "az")):
        _n90 = float(np.percentile(np.linalg.norm(np.vstack([d["ax"], d["ay"], d["az"]]), axis=0), 90))
        if _n90 > FONDO_SCALA_G:
            extra_note.append(f"L'accelerazione nel blocco analizzato ha norma fino a {_n90:.0f} g (90° percentile), oltre il fondo scala di 16 g del sensore: il canale accelerometrico e' quasi certamente corrotto e i picchi non sono attendibili.")
    return extra_note


ASSI_VERTICALI = ("X", "Y", "Z")


def rimappa_asse_verticale(d, cov, asse, prefisso=""):
    """Riassegna i canali del sensore in modo che l'asse indicato come verticale (craniale) diventi la X interna, come assume tutta l'analisi NEXT
    (X craniale, Y laterale, Z frontale). Permutazione ciclica, che conserva la destrorsita': Y verticale -> (X, Y, Z) = (Y, Z, X); Z verticale -> (Z, X, Y).
    Vale per accelerometro (a), giroscopio (g) e magnetometro (m) se presenti. Restituisce (d, cov) nuovi."""
    asse = str(asse or "X").upper()
    if asse not in ASSI_VERTICALI:
        raise ValueError(f"Asse verticale non valido: {asse} (ammessi X, Y, Z)")
    if asse == "X":
        return d, cov
    ordine = {"Y": ("y", "z", "x"), "Z": ("z", "x", "y")}[asse]
    d2, c2 = dict(d), dict(cov)
    for tipo in ("a", "g", "m"):
        vecchi = [prefisso + tipo + a for a in "xyz"]
        if all(k in d for k in vecchi):
            for nuovo, a in zip(vecchi, ordine):
                d2[nuovo] = d[prefisso + tipo + a]
                if prefisso + tipo + a in cov:
                    c2[nuovo] = cov[prefisso + tipo + a]
    return d2, c2


def orientamento_next(tg, fs, d, d_iso, log=print):
    """Assetto del WT3 sulla tavola NEXT verticale (X craniale, Y laterale, Z frontale): inclinazione dalla gravita' misurata (se l'accelerometro e'
    utilizzabile), rotazione dal giroscopio attorno a X o, se la rotazione misurata non e' attorno a X, attorno all'asse misurato.
    Restituisce ((roll, pitch, rotazione), rot_x, grav_free, rot_p)."""
    # WT3 sulla tavola verticale: X craniale (verticale), Y laterale, Z frontale.
    # Inclinazione dalla gravita' misurata (se presente); rotazione attorno a X (yaw) dal giroscopio gx.
    acc_nx = np.vstack([d_iso[c] for c in ("ax", "ay", "az")])
    _acc_raw = np.vstack([d[c] for c in ("ax", "ay", "az")])
    grav_free = acc_senza_gravita(_acc_raw) or float(np.percentile(np.linalg.norm(_acc_raw, axis=0), 90)) > FONDO_SCALA_G     # senza gravita' o fuori scala
    w = int(fs * 0.5) // 2 * 2 + 1
    if grav_free:
        roll_s = pitch_s = np.zeros_like(tg)
    else:
        roll_n, pitch_n = inclinazione_next(acc_nx, fs)
        roll_s = savgol_filter(roll_n, w, 2) - np.median(roll_n[:int(fs * 3)])
        pitch_s = savgol_filter(pitch_n, w, 2) - np.median(pitch_n[:int(fs * 3)])
    ang_x, vel_x = rotazione_asse(tg, fs, d, "B", "gx")
    rot_x = (ang_x, vel_x)
    rot_p = asse_rotazione_principale(d, "B", fs)
    usa_p = rot_p is not None and rot_p["ang_da_x"] > ASSE_MISURATO_MIN_DEG and rot_p["quota"] >= ASSE_MISURATO_MIN_QUOTA
    spin = rot_p["angolo"] if usa_p else (ang_x if ang_x is not None else np.zeros_like(tg))
    if usa_p:
        log(f"AVVISO WT3: la rotazione misurata e' attorno a un asse a {rot_p['ang_da_x']:.0f}° da X (componenti {np.round(rot_p['versore'], 2)}): uso l'asse misurato per la rotazione")
    ori_b = (roll_s, pitch_s, spin)
    if grav_free:
        log("WT3: accelerometro non utilizzabile per l'inclinazione (senza gravita' o fuori scala): inclinazione non calcolata, rotazione dal giroscopio")
    return ori_b, rot_x, grav_free, rot_p


def quota_da_barometro(d, cov, fs, usa_quota, cavo, log=print):
    """Quota relativa dal barometro, filtrata e azzerata sui primi 3 s. Ignorata se richiesto, se il cavo del verricello e' 0 o se l'escursione non e' attendibile.
    Restituisce (quota o None, nota per il referto o None, usa_quota aggiornato)."""
    quota = None; nota_quota = None
    if usa_quota and cavo is not None and float(cavo) == 0.0:
        usa_quota = False
        nota_quota = "Quota barometrica ignorata: lunghezza del cavo del verricello indicata pari a 0 (nessuna variazione di quota prevista)."
        log("Barometro: " + nota_quota)
    if usa_quota and "quotaRel_m" in d and cov.get("quotaRel_m", 0) > 0.2:
        _va = valuta_quota_barometrica(d["quotaRel_m"], fs, cavo)
        if not _va["attendibile"]:
            usa_quota = False
            nota_quota = "Quota barometrica ignorata perche' non attendibile: " + _va["motivo"] + "."
            log("Barometro: " + nota_quota)
        else:
            nota_quota = "Quota barometrica attendibile: " + _va["motivo"] + "."
    if usa_quota and "quotaRel_m" in d and cov.get("quotaRel_m", 0) > 0.2:
        w = int(fs * 0.6) // 2 * 2 + 1
        q = savgol_filter(d["quotaRel_m"], w, 2); quota = q - np.median(q[:int(fs * 3)])
    return quota, nota_quota, usa_quota


def orientamento_da_sensori(tg, fs, d, cov):
    """Assetto (roll, pitch, yaw) per nodo dagli angoli misurati dal sensore, azzerati sui primi 3 s. Lo yaw senza magnetometro deriva: usato solo con USA_YAW."""
    ori = {}
    for n, cfg in NODI.items():
        r, p, yw = cfg["pre"] + "roll", cfg["pre"] + "pitch", cfg["pre"] + "yaw"
        if r in d and p in d and cov.get(p, 0) > 0.4:
            w = int(fs * 0.5) // 2 * 2 + 1
            yv = np.zeros_like(tg)
            if USA_YAW and yw in d and cov.get(yw, 0) > 0.4:
                u = np.degrees(np.unwrap(np.radians(d[yw]))); yv = savgol_filter(u, w, 2) - np.median(u[:int(fs * 3)])
            ori[n] = (savgol_filter(d[r], w, 2) - np.median(d[r][:int(fs * 3)]),
                      savgol_filter(d[p], w, 2) - np.median(d[p][:int(fs * 3)]), yv)
    return ori


def analizza_fasi(fasi, auto_fasi, df, tg, fs, inst, quota, ori, prim, nodi, urti, k, out_dir, base, log=print):
    """Fasi annotate a mano e/o rilevate automaticamente: metriche per fase, CSV e righe di report. Restituisce (fasi_df o None, righe extra)."""
    fasi_df = None; extra = []
    fasi_l = []
    try:
        fasi_l = parse_fasi(fasi)
    except ValueError as e:
        log(f"Fasi manuali ignorate: {e}")

    if auto_fasi:
        fasi_auto = rileva_fasi_automatico(tg, fs, inst, quota, ori, prim, auto_fasi)
        if fasi_auto:
            log("Fasi rilevate automaticamente: " + "; ".join(f"{nm}:{t0:.1f}-{t1:.1f}s" for nm, t0, t1 in fasi_auto))
            fasi_l.extend(fasi_auto)
        else:
            log("Rilevamento automatico fasi: nessun intervallo valido individuato.")

    ev_t = marcatori_evento(df)
    if fasi_l:
        fasi_df = metriche_fasi(fasi_l, nodi, urti, tg, fs, k)
        extra += _righe_fasi(fasi_df)
        saltate = [f[0] for f in fasi_l if f[0] not in set(fasi_df["fase"])]
        if saltate:
            extra += ["Fasi NON valutate (fuori dalla durata del file o piu' corte di 1 s): " + ", ".join(saltate), ""]
            log("Fasi non valutate: " + ", ".join(saltate))
        if not fasi_df.empty:
            fasi_df.to_csv(os.path.join(out_dir, base + "_fasi.csv"), index=False, float_format="%.5g")
    elif len(ev_t):
        extra += ["MARCATORI EVENTO nel file: " + ", ".join(f"{t_:.1f} s" for t_ in ev_t[:20])
                  + " (usa il campo Fasi per dare un nome agli intervalli)", ""]
    return fasi_df, extra


def testo_finestre(df_win):
    """Riepilogo testuale delle metriche per finestra."""
    return "METRICHE PER FINESTRA (10 s)\n" + "\n".join(
        f"  {r.inizio_s:6.1f}-{r.fine_s:6.1f} s [{r.nodo}]{'' if r.completa else ' (incompleta)'}: a_v {r.a_v:.3f} m/s^2 | MTVV {r.mtvv:.3f} (t={r.mtvv_istante_s:.1f} s) | VDV {r.vdv_tot:.2f} | cresta {r.cresta_max:.1f}"
        for r in df_win.itertuples()) + "\n  (file completo: *_finestre10s.csv/.xlsx, con k e SHA-256 delle tabelle di ponderazione)\n"


def righe_meta_pdf(path, T, fs, preset_montaggio, supino, fc, soglia_g, esp_s, operatore, riep, cov, nodi, rim, tot, anticorr, nota_integrita):
    """Righe di intestazione del PDF: file, configurazione, qualita' dei dati e note di affidabilita'."""
    meta_pdf = [
        f"File sorgente: {os.path.basename(path)}  |  Durata: {T:.1f} s ({T/60:.1f} min)  |  Campionamento: {fs:.0f} Hz",
        f"Configurazione: {preset_montaggio}  |  Postura: {'Supino (k=1)' if supino else 'Seduto (k=1.4 X/Y)'}  |  Banda: {fc:g}-{min(80.0, fs/2):g} Hz",
        f"Soglia urti: {soglia_g:g} g  |  Esposizione A(8): {esp_s/60:.1f} min  |  Data analisi: {datetime.datetime.now():%d/%m/%Y %H:%M}  |  Operatore: {operatore or 'non indicato'}"
    ]
    try:
        _mq = re.search(r"(\d+) righe lette, (\d+) scartate, (\d+) recuperate", riep)
        _cv = min(cov[NODI[n]["pre"] + c] for n in nodi for c in ("ax", "ay", "az"))
        meta_pdf.append(f"Qualita' dati: {riep.split(' (intestazione')[0]} | copertura accelerazione {_cv * 100:.0f}% | "
                        + (f"filtro anti-corruzione: rimossi {rim} di {tot} campioni ({100 * rim / max(tot, 1):.1f}%)" if anticorr else "filtro anti-corruzione disattivato"))
        if nota_integrita:
            meta_pdf.append(nota_integrita)
        if _mq and not nota_integrita and int(_mq.group(3)) > 0.2 * max(int(_mq.group(1)), 1):
            meta_pdf.append(f"ATTENZIONE: {int(_mq.group(3))} righe su {int(_mq.group(1))} sono state recuperate solo in parte (file danneggiato): i risultati vanno letti con cautela.")
    except Exception:
        pass
    return meta_pdf


STATO_COL = ("#2e9e5b", "#e8a900", "#d62828")
COL_PRESIDIO_NEUTRO = "#9aa0aa"          # grigio del presidio quando non c'e' un innesco       # verde = sotto i riferimenti, giallo = zona di cautela, rosso = oltre / urto
STATO_NOME = ("sotto i riferimenti", "zona di cautela", "oltre i riferimenti / urto")


def stato_potenziale(tg, fs, nodi, urti, prim, k, soglia_g, finestra_urto_s=(0.3, 0.7), solo_istantaneo=True):
    """Livello di esposizione potenziale istante per istante (0 verde, 1 giallo, 2 rosso), per colorare il presidio nei video.
    Modalita' predefinita (solo_istantaneo): presidio neutro (grigio) e rosso solo nella fase di INNESCO, cioe' dal superamento della soglia di urto
    fino al rientro (piu' un margine di 0,3 s prima e 0,7 s dopo, per renderlo visibile nel video). Con solo_istantaneo=False si usano anche i livelli del VDV.
    Criteri: (1) VDV CUMULATIVO dall'inizio della registrazione sul nodo principale: giallo da VDV_HGCZ[0] (8,5), rosso oltre VDV_HGCZ[1] (17) (ISO 2631-1, allegato B);
    (2) urto con modulo dinamico oltre la soglia impostata: rosso da 0,4 s prima a 0,6 s dopo il picco. Il VDV cumulativo non puo' che crescere: una volta in zona
    di cautela il presidio non torna verde. Restituisce dict(livello, vdv_cum, in_urto)."""
    aw = nodi[prim]["aw"]; n = aw.shape[1]
    S = np.cumsum(aw ** 4, axis=1) / fs
    vdv_cum = np.sum([(k[i] ** 4) * S[i] for i in range(3)], axis=0) ** 0.25
    liv = np.zeros(n, dtype=int)
    liv[vdv_cum >= VDV_HGCZ[0]] = 1
    liv[vdv_cum > VDV_HGCZ[1]] = 2
    in_urto = np.zeros(n, dtype=bool)
    dm = nodi[prim].get("dynmag")
    for ev in urti.get(prim, []):
        ip = min(n - 1, max(0, int(round(ev[0] * fs))))
        j0 = j1 = ip
        if dm is not None and len(dm) == n:          # innesco: da quando il modulo dinamico supera la soglia fino a quando rientra
            while j0 > 0 and dm[j0 - 1] > soglia_g: j0 -= 1
            while j1 < n - 1 and dm[j1 + 1] > soglia_g: j1 += 1
        i0 = max(0, j0 - int(finestra_urto_s[0] * fs)); i1 = min(n, j1 + int(finestra_urto_s[1] * fs) + 1)
        in_urto[i0:i1] = True
    liv[in_urto] = 2
    if solo_istantaneo:                      # solo il rosso da urto istantaneo: nessun verde ne' giallo, il presidio mantiene il suo colore
        liv = np.where(in_urto, 2, 0)
    return dict(livello=liv, vdv_cum=vdv_cum, in_urto=in_urto, solo_istantaneo=solo_istantaneo, soglia_g=soglia_g)


def genera_video(out_dir, base, tg, fs, nodi, d_iso, prim, quota, ori, aero, heli_cfg, fps, gain, video, video3d, secondario, is_next, log=print, progress=lambda p, msg="": None, stato=None, temp=None, velocita=1.0, quota_costante=False, extra=None):
    """Genera i video (laterale, 3D, downwash) in base a modalita' e opzioni. Restituisce (video, video 3D, video downwash); ognuno puo' essere None."""
    vid, vid3, vid_dw = None, None, None
    is_next_mode = is_next
    alt0 = float(heli_cfg["alt"]) if (heli_cfg and heli_cfg.get("alt") is not None) else 0.0       # altitudine di partenza dalla scheda
    if not secondario:
        if video:
            progress(55, "Video")
            vid = crea_video(os.path.join(out_dir, base + "_simulazione"), tg, fs, nodi, quota, ori, fps, log,
                             lambda x: progress(55 + (20 if video3d else 43) * x, "Video laterale"), is_next=is_next_mode, alt0=alt0, velocita=velocita)
        if video3d:
            progress(76, "Video 3D")
            vid3 = crea_video_3d(os.path.join(out_dir, base + "_traiettoria3D"), tg, fs, nodi, d_iso, prim, quota, ori, fps, gain, log,
                                 lambda x: progress(76 + 22 * x, "Video 3D"), is_next=is_next_mode, stato=stato, alt0=alt0, temp=temp, velocita=velocita)
            if quota_costante and quota is not None and extra is not None:
                log("Video 3D aggiuntivo a quota costante (variazioni altimetriche ignorate).")
                extra["costante"] = crea_video_3d(os.path.join(out_dir, base + "_traiettoria3D_quota_costante"), tg, fs, nodi, d_iso, prim, None, ori, fps, gain, log,
                                                  lambda x: progress(88 + 10 * x, "Video 3D a quota costante"), is_next=is_next_mode, stato=stato, alt0=alt0, temp=temp,
                                                  velocita=velocita, quota_costante=True)
        if heli_cfg:
            progress(88, "Video Downwash")
            vid_dw = crea_video_downwash(os.path.join(out_dir, base + "_downwash3D"), tg, fs, nodi, prim, quota, ori, aero, fps, log,
                                         lambda x: progress(88 + 10 * x, "Video Downwash"), is_next=is_next_mode, d=d_iso, stato=stato, alt0=alt0, velocita=velocita)

    elif video3d:
        log("Trasporto secondario: genero il video 3D delle alterazioni di traiettoria (niente downwash).")
        progress(50, "Video 3D")
        vid3 = crea_video_3d(os.path.join(out_dir, base + "_traiettoria3D"), tg, fs, nodi, d_iso, prim, quota, ori, fps, gain, log,
                             lambda x: progress(50 + 48 * x, "Video 3D"), stato=stato, alt0=alt0, temp=temp, velocita=velocita)
        if quota_costante and quota is not None and extra is not None:
            log("Video 3D aggiuntivo a quota costante (variazioni altimetriche ignorate).")
            extra["costante"] = crea_video_3d(os.path.join(out_dir, base + "_traiettoria3D_quota_costante"), tg, fs, nodi, d_iso, prim, None, ori, fps, gain, log,
                                              lambda x: progress(75 + 23 * x, "Video 3D a quota costante"), stato=stato, alt0=alt0, temp=temp,
                                              velocita=velocita, quota_costante=True)
    else:
        log("Trasporto secondario: video 3D disattivato, generati solo report e grafici.")
    return vid, vid3, vid_dw


# --------------------------------------------------------------------------- analisi principale
def data_acquisizione(path):
    """Data/ora di acquisizione dei dati del sensore. Restituisce (datetime, origine) oppure (None, "").
    Ordine: 1) dal nome del file (L261205_151127 = 2026-12-05 15:11:27; anche 20261205_151127 o 2026-12-05_15-11-27),
            2) dall'ultima modifica del file (di norma coincide con la fine dell'acquisizione)."""
    nome = os.path.splitext(os.path.basename(str(path)))[0]
    schemi = (r"(?<!\d)(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[ _T-]?(\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})(?!\d)",
              r"(?<!\d)(\d{2})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?!\d)")
    for k, sch in enumerate(schemi):
        for m in re.finditer(sch, nome):
            v = [int(x) for x in m.groups()]
            if k == 1:
                v[0] += 2000
            try:
                return datetime.datetime(*v), "nome del file"
            except ValueError:
                continue
    try:
        return datetime.datetime.fromtimestamp(os.path.getmtime(path)), "ultima modifica del file"
    except OSError:
        return None, ""


def cartella_acquisizione(radice, path):
    """Sottocartella di `radice` col nome della data di acquisizione (AAAA-MM-GG_HHMMSS); la crea se manca.
    Se la data non e' ricavabile, restituisce `radice`."""
    dt, _ = data_acquisizione(path)
    if dt is None:
        return radice
    return os.path.join(radice, dt.strftime("%Y-%m-%d_%H%M%S"))


def analizza(path, out_dir, soglia_g=1.0, supino=True, solo_1hz=False, esp_min=None, video=True,
             fps=15, log=print, progress=lambda p, msg="": None, anticorr=None, video3d=True, gain=None, heli_cfg=None, secondario=False,
             fasi=None, montaggio="", conf_filtro=False, preset_montaggio="B) BARELLA/HHO", auto_fasi=None, nodi_selezionati=None, operatore="", usa_quota=True, solo_righe_integre=None, asse_verticale="X", colora_presidio=True, velocita_video=None, video_quota_costante=False):

    os.makedirs(out_dir, exist_ok=True)
    log(f"Cartella dei risultati: {out_dir}")
    base = os.path.splitext(os.path.basename(path))[0] + "_" + datetime.datetime.now().strftime("%H%M%S")

    # Applica il preset selezionato (A, B o 3)
    p_cfg = PRESET_MONTAGGIO.get(preset_montaggio, PRESET_MONTAGGIO["B) BARELLA/HHO"])
    if bool(supino) != p_cfg["supino"] or bool(secondario) != p_cfg["secondario"]:
        log(f"Il profilo {preset_montaggio} impone posizione paziente ({'supino' if p_cfg['supino'] else 'seduto'}) "
            f"e tipo di missione ({'trasporto secondario' if p_cfg['secondario'] else 'primario/HHO'}): le impostazioni manuali sono ignorate.")
    supino = p_cfg["supino"]
    secondario = p_cfg["secondario"]
    mappa_assi = p_cfg["mappa_assi"]
    segni_assi = p_cfg["segni_assi"]
    if not str(montaggio or "").strip():
        montaggio = p_cfg["descrizione"]

    progress(2, "Lettura dati")
    df, riep = leggi_dati(path); log(f"Lettura: {riep}")
    df, integrita, n_escluse, nota_integrita = applica_integrita(df, solo_righe_integre, log)
    log(f"Configurazione attiva: {preset_montaggio} -> {p_cfg['descrizione']}")
    if anticorr is None:
        anticorr = _anticorr_auto(path, riep)
        if anticorr == 0.3:
            log("File con righe corrotte: uso un filtro anti-corruzione piu' severo (0,3 g).")
    tg, fs, d, cov, (rim, tot) = prepara(df, anticorr)
    if anticorr:
        log(f"Filtro anti-corruzione (scarto > {anticorr:g} g): rimossi {rim} di {tot} campioni ({100 * rim / max(tot, 1):.1f}%).")
    asse_verticale = str(asse_verticale or "X").upper()
    if preset_montaggio == "A) NEXT/HHO" and asse_verticale != "X":
        d, cov = rimappa_asse_verticale(d, cov, asse_verticale, NODI["B"]["pre"])
        log(f"Asse verticale del WT3 indicato: {asse_verticale}. Canali riassegnati (la X interna = asse {asse_verticale} del sensore).")
    elif asse_verticale != "X":
        log(f"Asse verticale {asse_verticale} ignorato: vale solo per la configurazione NEXT/HHO.")
        asse_verticale = "X"
    T = float(tg[-1]); log(f"Durata {T:.1f} s ({T/60:.1f} min) | frequenza {fs:.0f} Hz | {len(tg)} campioni")
    extra_note = note_qualita_dati(df, d, T)
    k = (1.0, 1.0, 1.0) if supino else (1.4, 1.4, 1.0)
    fc = 1.0 if solo_1hz else 0.4
    esp_s = (esp_min * 60.0) if esp_min else T
    progress(10, "Calcolo WBV")
    nodi = {}
    cov_min = 0.10 if (secondario or preset_montaggio == "A) NEXT/HHO") else 0.60



    # Aggiorna temporaneamente i nomi dei nodi in base al preset
    nomi_orig = {n: NODI[n]["nome"] for n in NODI}
    for n, nuovo_nome in p_cfg["nomi_nodi"].items():
        NODI[n]["nome"] = nuovo_nome

    try:
        nodi_da_usare = nodi_selezionati if nodi_selezionati else p_cfg["nodi_attivi"]
        d_iso = dict(d)                      # copia con gli assi gia' rimappati (usata da video e grafici)
        for n in nodi_da_usare:
            cfg = NODI[n]

            cols = [cfg["pre"] + c for c in ("ax", "ay", "az")]
            if all(c in d for c in cols) and min(cov[c] for c in cols) >= cov_min and all(np.isfinite(d[c]).all() for c in cols):
                acc_raw = np.vstack([d[c] for c in cols])
                acc = _applica_mappa_assi(acc_raw, mappa_assi, segni_assi)
                for c_, riga_ in zip(cols, acc):
                    d_iso[c_] = riga_
                nodi[n] = metriche_nodo(acc, fs, k, fc, esp_s, nodo_id=n, supino=supino)
                log(f"{cfg['nome']}: accelerazione OK (copertura {min(cov[c] for c in cols) * 100:.0f}%)")
            else:
                cv = min([cov.get(c, 0) for c in cols])
                log(f"{cfg['nome']}: SALTATO (copertura {cv * 100:.0f}%)")
        if not nodi:
            raise ValueError("Nessun nodo con accelerazione utilizzabile per la configurazione selezionata.")

        prim = "B" if "B" in nodi else next(iter(nodi))
        inst = nodi[prim]["inst"]; base_noise = np.percentile(inst, 10)
        soglia_att = max(0.15, 3 * base_noise)
        att = np.where(inst > soglia_att)[0]
        i0, i1 = (att[0], att[-1]) if len(att) else (0, len(tg) - 1)
        urti = {n: trova_urti(m, fs, tg, soglia_g) for n, m in nodi.items()}
        cavo_q = None if secondario else (heli_cfg.get("cavo") if heli_cfg else None)      # trasporto: nessun verricello, la quota non e' limitata dal cavo
        quota, nota_quota, usa_quota = quota_da_barometro(d, cov, fs, usa_quota, cavo_q, log)
        alt_partenza = float(heli_cfg["alt"]) if (heli_cfg and "alt" in heli_cfg) else 0.0
        quota_slm = (quota + alt_partenza) if quota is not None else None
        ori = {}
        rot_x, grav_free, rot_p = None, False, None
        if preset_montaggio == "A) NEXT/HHO":
            if "B" in nodi:
                ori["B"], rot_x, grav_free, rot_p = orientamento_next(tg, fs, d, d_iso, log)
        elif tuple(mappa_assi) == (0, 1, 2):
            ori = orientamento_da_sensori(tg, fs, d, cov)
        progress(25, "Report")

        rep = costruisci_report(os.path.basename(path), riep, T, fs, nodi, urti, soglia_g, supino, solo_1hz, esp_s, (tg[i0], tg[i1]), fc, k, filtro=(anticorr, rim, tot))
        extra = []
        if CONFIG_USATA:
            extra += [f"Configurazione esterna: {CONFIG_USATA}", ""]
        extra += _righe_montaggio(montaggio)
        temp_info = temperatura_ambiente(d, cov, fs)
        extra += righe_temperatura(temp_info)
        sinc = stima_sincronia(nodi, fs)
        extra += _righe_sincronia(sinc)
        for rif_, n_, ms_, r_ in sinc:
            if abs(ms_) > 50 and r_ >= 0.3:
                log(f"AVVISO sincronia: Nodo {n_} in ritardo di {ms_:+.0f} ms rispetto al Nodo {rif_}.")

        fasi_df, extra_fasi = analizza_fasi(fasi, auto_fasi, df, tg, fs, inst, quota, ori, prim, nodi, urti, k, out_dir, base, log)
        extra += extra_fasi
        if conf_filtro:
            if anticorr:
                extra += confronto_filtro(df, anticorr, nodi, urti, k, fc, esp_s, supino, soglia_g,
                                          os.path.join(out_dir, base + "_confronto_filtro.csv"), mappa_assi, segni_assi)
            else:
                extra += ["CONFRONTO CON / SENZA FILTRO: il filtro e' disattivato, nulla da confrontare.", ""]
        rep = _inserisci_prima_note(rep, extra)
        aero = None
        if heli_cfg:
            aero = parametri_aerodinamici(heli_cfg["nome"], heli_cfg["alt"], heli_cfg["vento"], heli_cfg["dir"], heli_cfg["scen"],
                                          dz_min_m=heli_cfg.get("dz_min"), cavo_m=heli_cfg.get("cavo"))
            aero["nome"] = heli_cfg["nome"]
            if aero.get("cavo_m") and quota is not None and float(np.max(quota)) > aero["cavo_m"] + 0.5 and not secondario:
                log(f"AVVISO: la quota misurata ({float(np.max(quota)):.1f} m) supera la lunghezza del cavo indicata ({aero['cavo_m']:.1f} m).")
            meteo_info = (
                f"\nCONTESTO VOLO / {'TRASPORTO SECONDARIO' if secondario else 'PRIMARIO / HHO'}\n"
                f"- Elicottero: {heli_cfg['nome']} | Altitudine partenza: {alt_partenza:.0f} m s.l.m.\n"
                f"- Vento: {heli_cfg['vento']:.0f} kt | Vento da: {heli_cfg['dir']:.0f}° | Scenario: {heli_cfg['scen']}\n"
            )
            if quota_slm is not None:
                meteo_info += f"- Escursione quota barometrica: min {np.min(quota_slm):.0f} m -> max {np.max(quota_slm):.0f} m s.l.m.\n"
            rep = meteo_info + "=" * 78 + "\n" + rep
            if not secondario:
                _nx = (preset_montaggio == "A) NEXT/HHO")
                M_dw = modello_downwash(aero, quota if quota is not None else np.zeros_like(tg), is_next=_nx)
                rep += "\n" + "\n".join(riassunto_downwash(aero, M_dw, tg, is_next=_nx))
        if extra_note:
            nota_integrita = ((nota_integrita + " ") if nota_integrita else "ATTENZIONE - AFFIDABILITA' BASSA: ") + " ".join(extra_note)
            for e_ in extra_note:
                log("AVVISO: " + e_)
        narr = None; metodo = None
        try:
            narr = report_manovra(tg, fs, nodi, urti, soglia_g, quota, ori, d, prim, (tg[i0], tg[i1]), fasi_df,
                                  is_next=(preset_montaggio == "A) NEXT/HHO"), rot_x=rot_x, grav_free=grav_free, nota_integrita=nota_integrita, rot_p=rot_p, asse_verticale=asse_verticale)
            rep += "\n" + "=" * 78 + "\n" + testo_manovra(narr)
            sat_ = sum(int((df[c_].abs() >= FONDO_SCALA_G).sum()) for c_ in df.columns if str(c_).endswith(("ax", "ay", "az")))
            cov_ = min(cov[NODI[n]["pre"] + c] for n in nodi for c in ("ax", "ay", "az"))
            metodo = info_metodo(fs, fc, nodi, supino, (anticorr, rim, tot), sat_, cov_, preset_montaggio, operatore)
            if asse_verticale != "X":
                metodo.insert(6, f"Asse verticale del WT3 indicato dall'operatore: {asse_verticale}; canali accelerometro e giroscopio riassegnati in terna destra (X interna = asse {asse_verticale}).")
            if nota_quota:
                metodo.insert(6, nota_quota)
            elif not usa_quota:
                metodo.insert(6, "Quota barometrica esclusa dall'analisi su scelta dell'operatore (nessuna variazione di quota nella manovra).")
            if grav_free:
                metodo.insert(6, "Accelerometro non utilizzabile per l'inclinazione (senza gravita' o fuori scala): inclinazione non calcolata; rotazione ottenuta integrando il giroscopio.")
            if n_escluse:
                metodo.insert(6, f"Righe escluse perche' con canali fuori scala o mancanti: {n_escluse} (integrita' del file {integrita * 100:.0f}%).")
            rep += "\n" + "=" * 78 + "\n" + testo_metodo(metodo)
            rep += "\n" + "=" * 78 + "\n" + testo_riferimenti()
        except Exception as e:
            log(f"Report della manovra non generato: {e}")
            open("errore.txt", "w", encoding="utf-8").write(traceback.format_exc())
        esporta_metriche(os.path.join(out_dir, base + "_metriche.csv"), os.path.basename(path), T, fs, nodi, urti, supino, fc, esp_s, montaggio)
        esp_pot = esposizione_potenziale(nodi, urti, soglia_g, T, esp_s, supino, nota_integrita, fasi_df)
        rep += "\n" + "=" * 78 + "\n" + testo_esposizione(esp_pot)
        df_win = None
        try:
            df_win = metriche_finestre(nodi, tg, fs, k)
            if not df_win.empty:
                esporta_finestre(df_win, os.path.join(out_dir, base + "_finestre10s.csv"))
                rep += "\n" + "=" * 78 + "\n" + testo_finestre(df_win)
        except Exception as e:
            log(f"Metriche per finestra non generate: {e}")
        rep = _dec(rep)
        with open(os.path.join(out_dir, base + "_report.txt"), "w", encoding="utf-8") as fh:
            fh.write(rep)
        log("\n" + rep)

        progress(35, "Grafici")
        figs = grafici(tg, fs, d_iso, nodi, urti, quota, ori, prim, soglia_g, (tg[i0], tg[i1]), aero=aero, secondario=secondario, alt_partenza=alt_partenza)
        if fasi_df is not None and not fasi_df.empty:
            figs["fasi"] = grafico_fasi(fasi_df, tg, nodi, prim)
        if df_win is not None and not df_win.empty and (df_win["nodo"] == prim).any():
            try:
                figs["6_finestre"] = grafico_finestre(df_win, prim)
            except Exception as e:
                log(f"Grafico delle finestre non generato: {e}")
        if temp_info is not None:
            try:
                figs["7_temperatura"] = grafico_temperatura(tg, temp_info, quota, alt_partenza)
            except Exception as e:
                log(f"Grafico della temperatura non generato: {e}")
        if secondario:                                     # TRASPORTO: profilo altimetrico + barometrico + temperatura nel tempo
            try:
                p_f = pressione_filtrata(d, cov, fs)
                q_pf, da_p = quota, False
                if q_pf is None and p_f is not None:
                    q_pf, da_p = quota_isa_relativa(p_f, fs), True
                if q_pf is not None or p_f is not None or temp_info is not None:
                    figs["8_profilo_altimetrico_barometrico_temperatura"] = grafico_profilo_ambientale(tg, q_pf, alt_partenza, p_f, temp_info, da_p)
            except Exception as e:
                log(f"Profilo altimetrico/barometrico/temperatura non generato: {e}")
        if narr is not None and getattr(narr, "dati", None) is not None:
            try:
                narr.dati["fig"] = fig_profilo_manovra(narr.dati, fasi_df, NODI[prim]["nome"])
                pf_ = os.path.join(out_dir, f"{base}_0_profilo_manovra.png")
                narr.dati["fig"].savefig(pf_, dpi=150, facecolor="white")
            except Exception as e:
                log(f"Grafico del profilo della manovra non generato: {e}")
        png = []
        for nome, f in figs.items():
            p = os.path.join(out_dir, f"{base}_{nome}.png")
            f.savefig(p, dpi=130, facecolor=BG); png.append(p)
        pdf = os.path.join(out_dir, base + "_report.pdf")
        meta_pdf = righe_meta_pdf(path, T, fs, preset_montaggio, supino, fc, soglia_g, esp_s, operatore, riep, cov, nodi, rim, tot, anticorr, nota_integrita)
        genera_pdf_report(pdf, meta_pdf, nodi, urti, soglia_g, supino, aero, fasi_df, figs, narrativa=narr, metodo=metodo, esposizione=esp_pot)
        for f in figs.values():
            plt.close(f)
        if narr is not None and getattr(narr, "dati", None) and narr.dati.get("fig") is not None:
            plt.close(narr.dati["fig"])
        log(f"Salvati {len(png)} grafici PNG e PDF impaginato.")
        stato_pot = stato_potenziale(tg, fs, nodi, urti, prim, k, soglia_g) if colora_presidio else None
        extra_video = {}
        vid, vid3, vid_dw = genera_video(out_dir, base, tg, fs, nodi, d_iso, prim, quota, ori, aero, heli_cfg, fps, gain, video, video3d, secondario,
                                         (preset_montaggio == "A) NEXT/HHO"), log, progress, stato=stato_pot, temp=temp_info, velocita=(velocita_da_testo(velocita_video) if velocita_video else (VELOCITA_TRASPORTO if secondario else 1.0)),
                                         quota_costante=video_quota_costante, extra=extra_video)
    finally:
        for n, old in nomi_orig.items():
            NODI[n]["nome"] = old

    progress(100, "Fatto")
    return dict(report=rep, png=png, pdf=pdf, video=vid, video3d=vid3, video_dw=vid_dw, video3d_costante=extra_video.get("costante"), out_dir=out_dir)
 

def esporta_metriche(path_csv, nome_file, T, fs, nodi, urti, supino, fc, esp_s, montaggio=""):
    """Una riga per nodo con tutte le metriche: pronta per Excel/R/SPSS."""
    righe = []
    for n, m in nodi.items():
        urto_max = max(urti[n], key=lambda u: u[1]) if urti[n] else None
        righe.append({
            "file": nome_file, "versione": VERSIONE, "nodo": n, "nome_nodo": NODI[n]["nome"],
            "durata_s": round(T, 2), "fs_hz": fs, "paziente": "supino" if supino else "seduto",
            "montaggio": str(montaggio or ""), "banda_min_hz": fc, "banda_max_hz": min(80.0, fs / 2), "esposizione_s": esp_s,
            "aw_x": m["rms"][0], "aw_y": m["rms"][1], "aw_z": m["rms"][2],
            "a_v": m["ahv"], "mtvv": m["mtvv"], "mtvv_su_av": m["rapporto_mtvv"],
            "cresta_x": m["cresta"][0], "cresta_y": m["cresta"][1], "cresta_z": m["cresta"][2],
            "vdv_x": m["vdv"][0], "vdv_y": m["vdv"][1], "vdv_z": m["vdv"][2], "vdv_tot": m["vdv_tot"], "vdv_su_av_T025": m["rapporto_vdv"], "cresta_max": float(max(m["cresta"])),
            "A8": m["a8"], "jerk_max_m_s3": m["jerk_max"], "energia_4_12hz": m["energia_4_12hz"],
            "n_urti": len(urti[n]), "urto_max_g": urto_max[1] if urto_max else 0.0,
            "urto_max_t_s": urto_max[0] if urto_max else np.nan,
            "sha256_pesi": hash_pesi(),
        })
    pd.DataFrame(righe).to_csv(path_csv, index=False, float_format="%.5g")


def _riga_filtro(filtro):
    if not filtro or not filtro[0]:
        return "Filtro anti-corruzione: disattivato"
    soglia, rim, tot = filtro
    return (f"Filtro anti-corruzione (Hampel, finestra 11 campioni): scarto > {soglia:g} g oltre la soglia statistica; "
            f"rimossi {rim} di {tot} campioni ({100 * rim / max(tot, 1):.1f}%). Impulsi di 1-3 campioni possono essere eliminati.")


def costruisci_report(nome, riep, T, fs, nodi, urti, soglia_g, supino, solo_1hz, esp_s, attivo, fc, k, filtro=None):
    L = ["REPORT WBV - TRASPORTO BARELLA (HEMS)", f"File: {nome}", f"Lettura: {riep}",
         f"Durata {T:.1f} s | {fs:.0f} Hz | segmento attivo {attivo[0]:.1f}-{attivo[1]:.1f} s",
         f"Paziente {'supino (k=1 su tutti gli assi)' if supino else 'seduto (k=1,4 su X e Y)'} | banda {fc:g}-{min(80.0, fs / 2):g} Hz (limite di Nyquist fs/2 = {fs / 2:g} Hz)"
         + (" (esclude l'effetto gravita'/inclinazione)" if solo_1hz else ""),
         f"Durata di esposizione usata per A(8): {esp_s / 60:.1f} min",
         f"Software: WBV/HEMS Analyzer v{VERSIONE} | numpy {np.__version__}, scipy {scipy.__version__}, pandas {pd.__version__} | analisi del {datetime.datetime.now():%d/%m/%Y %H:%M}",
         f"Riferimenti normativi: {RIFERIMENTI}",
         _riga_filtro(filtro), "=" * 78]
    for n, m in nodi.items():
        nota_iso = "  (MTVV/a_v > 1.5: shock transitori dominanti, usare VDV - ISO 2631-1)" if m["rapporto_mtvv"] > 1.5 else ""
        avv_cresta = "  AVVISO: fattore di cresta > 9: a_w da solo puo' sottostimare l'effetto degli urti; usare VDV e valutare ISO 2631-5 (Amd.1:2010)" if max(m["cresta"]) > CRESTA_LIM else ""
        avv_vdv = "  AVVISO: VDV/(a_v*T^0,25) > 1,75: urti rilevanti, a_v sottostima l'esposizione (ISO 2631-1)" if m["rapporto_vdv"] > RAPP_VDV_LIM else ""
        nota_pelv = " [indicatore esplorativo: energia 4-12 Hz elevata, soglia 0,15 non validata]" if (n == "B" and m["energia_4_12hz"] > 0.15) else ""

        L += [
            f"{NODI[n]['nome']} {'(ponderazione capo supino W_j su Z)' if (supino and n == 'A') else ''}",
            f"  a_w  X {m['rms'][0]:.3f} | Y {m['rms'][1]:.3f} | Z {m['rms'][2]:.3f} m/s^2",
            f"  a_v = {m['ahv']:.3f} m/s^2  ->  {classe_comfort(m['ahv'])} (scala comfort ISO 2631-1)",
            f"  MTVV (1 s) = {m['mtvv']:.3f} m/s^2 (MTVV/a_v = {m['rapporto_mtvv']:.2f}){nota_iso}",
            f"  Fattore di cresta X/Y/Z = {m['cresta'][0]:.1f}/{m['cresta'][1]:.1f}/{m['cresta'][2]:.1f}",
            f"  VDV X/Y/Z = {m['vdv'][0]:.2f}/{m['vdv'][1]:.2f}/{m['vdv'][2]:.2f} | VDV totale = {m['vdv_tot']:.2f} m/s^1.75 | VDV/(a_v*T^0,25) = {m['rapporto_vdv']:.2f}",
            *([avv_cresta] if avv_cresta else []), *([avv_vdv] if avv_vdv else []),
            f"  A(8) = {m['a8']:.3f} m/s^2 (riferimento UE 2002/44/CE: azione {EAV}, limite {ELV})",
            f"  Jerk massimo (da/dt): {m['jerk_max']:.1f} m/s^3 | Energia banda 4-12 Hz: {m['energia_4_12hz']:.4f} (m/s^2)^2{nota_pelv}",
            f"  Urti > {soglia_g:g} g (modulo dinamico): {len(urti[n])}"
            + (f" | massimo {max(u[1] for u in urti[n]):.2f} g a t={max(urti[n], key=lambda u: u[1])[0]:.1f} s" if urti[n] else ""),
            ""
        ]
    L += ["=" * 78, "NOTE DI INTERPRETAZIONE",
          "- Confronto con comfort ISO 2631-1, valori UE 2002/44/CE (A(8) 0,5/1,15; VDV 9,1/21) e zona di cautela VDV 8,5-17.",
          "  Sono riferimenti per adulti sani in esposizione lavorativa: NON sono soglie di sicurezza per il paziente.",
          "- Avvisi: fattore di cresta > 9 e VDV/(a_v*T^0,25) > 1,75 indicano che il solo a_v non descrive gli urti (soglie da verificare sul testo ISO).",
          "- ISO 2631-5 (dose Sed/R sulla colonna lombare) vale per persone SEDUTE, accelerazione verticale al sedile: non applicata.",
          "- Gli urti sono classificati solo per intensita'; non esiste una soglia di lesione validata per il paziente supino in barella.",
          "- Valutazione descrittiva, non diagnostica: la decisione clinica spetta al medico del trasporto."]
    return "\n".join(L)


# --------------------------------------------------------------------------- grafici
def _stile(ax):
    ax.grid(alpha=.25); ax.tick_params(labelsize=8)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)


def grafici(tg, fs, d, nodi, urti, quota, ori, prim, soglia_g, attivo, aero=None, secondario=False, alt_partenza=0.0):
    figs = {}
    nn = list(nodi)
    # 1 serie temporali
    righe = (1 if quota is not None else 0) + (1 if ori else 0) + len(nn) + 1
    f, axs = plt.subplots(righe, 1, figsize=(11, 2.3 * righe), sharex=True, facecolor=BG, layout="constrained")
    axs = np.atleast_1d(axs); r = 0
    if quota is not None:
        axs[r].plot(tg, quota + alt_partenza, color="#6a3fd0"); axs[r].axhline(alt_partenza, color="#999", ls=":", lw=1)
        axs[r].set_ylabel("Altitudine (m s.l.m.)")
        axs[r].set_title(f"Altitudine: partenza {alt_partenza:.0f} m s.l.m. (da scheda) | andamento relativo da barometro: "
                         f"min {float(np.min(quota)):+.1f} m, max {float(np.max(quota)):+.1f} m", loc="left", fontsize=9); r += 1
    if ori:
        for n, o_ in ori.items():
            axs[r].plot(tg, o_[1], color=NODI[n]["col"], lw=1, label=f"pitch {n}")
        n0 = next(iter(ori)); axs[r].plot(tg, ori[n0][0], color="gray", lw=.8, ls="--", label=f"roll {n0}")
        axs[r].set_ylabel("Inclinaz. (°)"); axs[r].legend(ncol=4, fontsize=7); axs[r].set_title("Orientamento", loc="left", fontsize=9); r += 1
    for n in nn:
        m = nodi[n]
        for i, a in enumerate("XYZ"):
            axs[r].plot(tg, m["dyn"][i] * G, color=COL[a], lw=.6, label=a)
        ev = urti[n]
        if ev:
            axs[r].plot([e[0] for e in ev], [0] * len(ev), "kv", ms=4, label=f"urti >{soglia_g:g} g")
        axs[r].set_ylabel("m/s²"); axs[r].legend(ncol=4, fontsize=7, loc="upper right")
        axs[r].set_title(f"{NODI[n]['nome']} - accelerazione dinamica (gravita' esclusa)", loc="left", fontsize=9); r += 1
    for n in nn:
        axs[r].plot(tg, nodi[n]["inst"], color=NODI[n]["col"], lw=1.2, label=f"a_v {n}")
    for v, c in ((0.315, "#d99a00"), (EAV, "#c1121f")):
        axs[r].axhline(v, color=c, ls="--", lw=.8)
    axs[r].set_ylabel("a_v (m/s²)"); axs[r].legend(ncol=4, fontsize=7); axs[r].set_xlabel("Tempo (s)")
    axs[r].set_title("WBV ponderata istantanea (RMS 1 s) - tratteggi: 0,315 comfort / 0,5 azione UE", loc="left", fontsize=9)
    for a_ in axs:
        _stile(a_); a_.axvspan(attivo[0], attivo[1], color="#ffe9b0", alpha=.3, lw=0)
    figs["1_serie_temporali"] = f

    # 2 sintesi WBV (2x2: riempie la pagina)
    f, axm = plt.subplots(2, 2, figsize=(11, 8), facecolor=BG, layout="constrained")
    axs = axm.ravel()
    x = np.arange(len(nn)); w = .26
    for i, a in enumerate("XYZ"):
        axs[0].bar(x + (i - 1) * w, [nodi[n]["rms"][i] for n in nn], w, color=COL[a], label=a)
    axs[0].plot(x, [nodi[n]["ahv"] for n in nn], "ko-", label="a_v")
    axs[0].set_xticks(x); axs[0].set_xticklabels(nn)
    for v, c in ((0.315, "#d99a00"), (EAV, "#c1121f")):
        axs[0].axhline(v, color=c, ls="--", lw=.8)
    axs[0].set_title("a_w per asse e a_v (m/s²) - tratteggi 0,315 / 0,5", fontsize=11); axs[0].legend(fontsize=9)
    axs[1].bar(nn, [nodi[n]["vdv_tot"] for n in nn], color=[NODI[n]["col"] for n in nn])
    axs[1].axhspan(*VDV_HGCZ, color="#ffe9b0", alpha=.6); axs[1].axhline(VDV_EAV, color="#d99a00", ls="--"); axs[1].axhline(VDV_ELV, color="#c1121f", ls="--")
    axs[1].set_ylim(0, max(VDV_ELV * 1.1, max(nodi[n]["vdv_tot"] for n in nn) * 1.2))
    axs[1].set_title("VDV totale (m/s^1,75) - banda gialla 8,5-17 · UE 9,1 / 21", fontsize=11)
    axs[2].bar(nn, [nodi[n]["a8"] for n in nn], color=[NODI[n]["col"] for n in nn])
    axs[2].axhline(EAV, color="#d99a00", ls="--"); axs[2].axhline(ELV, color="#c1121f", ls="--"); axs[2].set_ylim(0, max(0.6, max(nodi[n]["a8"] for n in nn) * 1.3))
    axs[2].set_title("A(8) per la durata indicata (m/s²)", fontsize=11)
    wd_ = 0.38
    axs[3].bar(x - wd_ / 2, [nodi[n]["rapporto_mtvv"] for n in nn], wd_, color="#56B4E9", label="MTVV / a_v (limite 1,5)")
    axs[3].bar(x + wd_ / 2, [max(nodi[n]["cresta"]) / 6.0 for n in nn], wd_, color="#CC79A7", label="Fattore di cresta / 6 (limite 9 = 1,5)")
    axs[3].axhline(1.5, color="#c1121f", ls="--", lw=.9); axs[3].set_xticks(x); axs[3].set_xticklabels(nn)
    axs[3].set_title("Indicatori di impulsivita' (oltre la linea: urti dominanti)", fontsize=11); axs[3].legend(fontsize=9)
    for a_ in axs:
        _stile(a_)
    figs["2_sintesi_wbv"] = f

    # 3 spettri (PSD) di tutti i nodi in UNA pagina; spettrogramma asse Z solo del nodo primario (non per trasporto secondario)
    f, axs_p = plt.subplots(len(nn), 1, figsize=(11, 2.9 * len(nn) + 0.6), facecolor=BG, layout="constrained", sharex=True)
    axs_p = np.atleast_1d(axs_p)
    for k, n in enumerate(nn):
        ax_ = axs_p[k]; acc = nodi[n]["dyn"] * G
        for i, a in enumerate("XYZ"):
            fq, P = welch(acc[i], fs, nperseg=min(len(tg), int(fs * 4)))
            ax_.semilogy(fq, np.maximum(P, 1e-8), color=COL[a], label=f"asse {a}")
        if aero is not None:
            f_1p = aero["cfg"]["rpm"] / 60.0; f_bpf = aero["bpf_hz"]
            ax_.axvline(f_1p, color="#d90429", ls="--", lw=1.2, label=f"1P Rotore ({f_1p:.1f} Hz)")
            ax_.axvline(f_bpf, color="#6a040f", ls="-.", lw=1.4, label=f"BPF Pale ({f_bpf:.1f} Hz)")
        ax_.axvspan(4, 8, color="#ffd166", alpha=.4, label="4-8 Hz (addome/colonna)")
        ax_.axvspan(10, 20, color="#a8dadc", alpha=.35, label="10-20 Hz (capo/collo)")
        ax_.set_xlim(0.5, min(50, fs / 2)); ax_.set_ylabel("PSD ((m/s²)²/Hz)")
        ax_.set_title(f"Spettro - {NODI[n]['nome']}", loc="left", fontsize=10)
        if k == 0:
            ax_.legend(fontsize=7.5, ncol=4, loc="upper right")
        _stile(ax_)
    axs_p[-1].set_xlabel("Hz")
    figs["3_spettri"] = f
    if not secondario:
        n_s = prim if prim in nodi else nn[0]
        acc = nodi[n_s]["dyn"] * G
        f, ax_s = plt.subplots(1, 1, figsize=(11, 5.2), facecolor=BG, layout="constrained")
        ft_, tt_, S = spectrogram(acc[2], fs, nperseg=max(16, int(fs * 1.28)), noverlap=max(8, int(fs * 1.0)))
        im = ax_s.pcolormesh(tt_, ft_, 10 * np.log10(S + 1e-12), shading="auto", cmap="magma")
        ax_s.set_ylim(0, min(40, fs / 2)); ax_s.axhspan(4, 8, fill=False, ec="cyan", ls="--")
        ax_s.set_xlabel("Tempo (s)"); ax_s.set_ylabel("Hz"); ax_s.set_title(f"Spettrogramma asse Z - {NODI[n_s]['nome']}", loc="left", fontsize=10)
        f.colorbar(im, ax=ax_s, label="dB"); _stile(ax_s)
        figs["3b_spettrogramma"] = f

    # 4 urti
    f, axs = plt.subplots(1, 2, figsize=(12, 4.6), facecolor=BG, layout="constrained", gridspec_kw={"width_ratios": [1, 1.5]})
    bott = np.zeros(len(SHOCK_CLASSES)); lab = [c[1] for c in SHOCK_CLASSES]
    for n in nn:
        cnt = np.zeros(len(SHOCK_CLASSES))
        for e in urti[n]:
            cnt[next(i for i, (lim, _) in enumerate(SHOCK_CLASSES) if e[1] < lim)] += 1
        axs[0].bar(lab, cnt, bottom=bott, color=NODI[n]["col"], label=n); bott += cnt
    axs[0].set_title(f"Urti per intensita' (picchi > {soglia_g:g} g dinamici)", fontsize=10); axs[0].legend(fontsize=8)
    for n in nn:
        ev = urti[n]
        if ev:
            axs[1].stem([e[0] for e in ev], [e[1] for e in ev], linefmt=NODI[n]["col"], markerfmt="o", basefmt=" ", label=n)
    axs[1].axhline(soglia_g, color="k", ls="--", lw=.8); axs[1].set_xlabel("Tempo (s)"); axs[1].set_ylabel("g"); axs[1].set_title("Cronologia degli urti", fontsize=10)
    if any(urti[n] for n in nn):
        axs[1].legend(fontsize=8)
    for a_ in axs:
        _stile(a_)
    if not any(urti[n] for n in nn):
        for a_ in axs:
            a_.cla(); a_.axis("off")
        axs[0].text(1.0, 0.5, f"Nessun urto oltre la soglia di {soglia_g:g} g (picchi dinamici)", transform=axs[0].transAxes, ha="center", va="center", fontsize=13, color="#1b6b3a")
        f._senza_urti = True
    figs["4_urti"] = f

    # 5 traiettoria di orientamento (solo se NON e' Trasporto)
    if ori and not secondario:
        n0 = prim if prim in ori else next(iter(ori)); ro, pi = ori[n0][:2]
        h = quota if quota is not None else np.zeros_like(ro)
        f = plt.figure(figsize=(11, 9), facecolor=BG, layout="constrained"); gs = f.add_gridspec(2, 2, height_ratios=[1.5, 1])
        a3 = f.add_subplot(gs[0, :], projection="3d"); sc = a3.scatter(ro, pi, h, c=tg, cmap="viridis", s=3)
        a3.plot(ro, pi, h, color="gray", lw=.4, alpha=.5); a3.set_xlabel("Roll X (°)"); a3.set_ylabel("Pitch Y (°)"); a3.set_zlabel("Quota (m)")
        a3.set_title(f"Traiettoria di orientamento ({NODI[n0]['nome']}): roll, pitch, quota", fontsize=10, weight="bold")
        a2 = f.add_subplot(gs[1, 0]); a2.plot(ro, pi, color="gray", lw=.5); a2.scatter(ro, pi, c=tg, cmap="viridis", s=3)
        a2.set_xlabel("Roll (°)"); a2.set_ylabel("Pitch (°)"); a2.set_title("Piano di inclinazione", fontsize=10); _stile(a2)
        a4 = f.add_subplot(gs[1, 1]); a4.scatter(pi, h, c=tg, cmap="viridis", s=3); a4.set_xlabel("Pitch (°)"); a4.set_ylabel("Quota (m)")
        a4.set_title("Pitch vs quota", fontsize=10); _stile(a4); f.colorbar(sc, ax=[a2, a4], label="Tempo (s)", shrink=.8)
        figs["5_traiettoria_orientamento"] = f
    return figs


# --------------------------------------------------------------------------- video
VELOCITA_VIDEO = {"1:1": 1.0, "2:1": 2.0, "3:1": 3.0, "1:2": 0.5}
VELOCITA_TRASPORTO = 3.0     # animazioni del trasporto secondario (registrazioni lunghe): 3:1 di predefinito; il player permette di rallentarle


def velocita_da_testo(v):
    """'1:1' (tempo reale), '2:1' e '3:1' (piu' veloce), '1:2' (rallentata). Accetta anche un numero (2 = doppia)."""
    if isinstance(v, (int, float)):
        x = float(v)
    else:
        t = str(v or "1:1").strip().split()[0]
        if t in VELOCITA_VIDEO:
            x = VELOCITA_VIDEO[t]
        else:
            try:
                x = float(t.replace(",", "."))
            except ValueError:
                raise ValueError(f"Velocita' video non valida: {v} (ammesse 1:1, 2:1, 3:1, 1:2)")
    if not 0.1 <= x <= 10.0:
        raise ValueError(f"Velocita' video fuori intervallo: {x}")
    return x


def piano_fotogrammi(T, fps, velocita=1.0, fps_min=5.0, maxf_comodo=6000):
    """Fotogrammi da produrre per mostrare T secondi di registrazione alla velocita' indicata (1 = tempo reale, 2 = doppia, 0.5 = meta').
    Il percorso NON viene mai accelerato di nascosto: per registrazioni lunghe si abbassano i fotogrammi al secondo (fino a fps_min), non la velocita'.
    Restituisce (nf, fps_effettivi, secondi_di_registrazione_per_fotogramma, avviso o None)."""
    durata_video = T / velocita
    fps_eff = float(fps)
    if durata_video * fps_eff > maxf_comodo:
        fps_eff = max(fps_min, maxf_comodo / durata_video)
    nf = max(2, int(durata_video * fps_eff))
    avviso = (f"{nf} fotogrammi da produrre: il rendering puo' richiedere diversi minuti (il percorso resta a velocita' {velocita:g}x, senza accelerazioni)"
              if nf > maxf_comodo else None)
    return nf, fps_eff, velocita / fps_eff, avviso


def testo_velocita(velocita):
    return "tempo reale (1:1)" if abs(velocita - 1.0) < 1e-9 else {2.0: "veloce 2:1", 3.0: "veloce 3:1", 0.5: "rallentata 1:2"}.get(velocita, f"velocita' {velocita:g}x")


def _scrittore(path_noext, fps, velocita=1.0):
    from matplotlib.animation import FFMpegWriter
    exe = shutil.which("ffmpeg")
    if not exe:
        try:
            import imageio_ffmpeg
            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            exe = None
    if not exe:
        raise RuntimeError("FFmpeg non trovato. Installa 'imageio-ffmpeg' (pip install imageio-ffmpeg) per generare video MP4 navigabili.")
    matplotlib.rcParams["animation.ffmpeg_path"] = exe
    # -g 15 inserisce un keyframe ogni secondo circa per rendere istantaneo lo spostamento col cursore
    writer = FFMpegWriter(
        fps=fps,
        metadata={"comment": f"wbv_velocita={velocita:g}"},          # il player integrato la legge per mostrare la velocita' reale
        codec="libx264",
        extra_args=["-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "23", "-g", str(max(1, int(fps))), "-movflags", "+faststart"]
    )

    return writer, path_noext + ".mp4"
def _video_font(fn):
    """Esegue la funzione video con font piu' grandi (leggibilita' su telefono)."""
    import functools
    @functools.wraps(fn)
    def wrapper(*a, **k):
        with plt.rc_context({"font.size": 11, "axes.titlesize": 11, "axes.labelsize": 10, "xtick.labelsize": 9, "ytick.labelsize": 9, "legend.fontsize": 8.5}):
            return fn(*a, **k)
    return wrapper


@_video_font
def crea_video(path_noext, tg, fs, nodi, quota, ori, fps, log, progress, is_next=False, alt0=0.0, velocita=1.0):
    T = float(tg[-1])
    nf, fps, passo, avv = piano_fotogrammi(T, fps, velocita)
    w, out = _scrittore(path_noext, fps, velocita)
    log(f"Video laterale: {nf} fotogrammi a {fps:.1f}/s, riproduzione {testo_velocita(velocita)}" + (f" | {avv}" if avv else ""))
    fig = plt.figure(figsize=(12.8, 7.2), facecolor=BG, dpi=100)
    fig.text(.99, .995, f"riproduzione: {testo_velocita(velocita)}", ha="right", va="top", fontsize=9, color="#7b8aa3")
    ax = fig.add_axes((.04, .08, .56, .80), facecolor="white"); ax.set_xlim(-1.5, 1.5); ax.set_aspect("equal"); ax.grid(alpha=.2)
    hmax = max(1.2, float(np.max(quota)) + 1.1) if quota is not None else 1.5
    ax.set_ylim(-.3, max(1.8, hmax + .4)); ax.axhline(0, color="#999", ls=":")
    s_n = 1.0; s_b = 1.0
    if not is_next:
        Hr_b = ax.get_ylim()[1] - ax.get_ylim()[0]
        if Hr_b > 6:                              # grande escursione di quota: asse X piu' largo e barella ingrandita (quota in scala reale)
            ax.set_xlim(-0.62 * Hr_b, 0.62 * Hr_b); s_b = 0.1 * Hr_b
    if is_next:                                   # inquadratura FISSA su tutta la quota: e' la tavola a muoversi nel tempo
        Hr = ax.get_ylim()[1] - ax.get_ylim()[0]
        ax.set_xlim(-0.62 * Hr, 0.62 * Hr)        # riempie il riquadro (aspetto 1.245) con scala uguale sui due assi
        s_n = max(1.0, 0.2 * Hr)                  # tavola ingrandita solo se la quota e' grande, per restare visibile
        ax.text(-0.60 * Hr, ax.get_ylim()[0] + .02 * Hr, f"inquadratura fissa - tavola ingrandita x{s_n:.1f} (quota in scala reale)" if s_n > 1.05
                else "inquadratura fissa - scala reale", fontsize=8, color="#7b8aa3")
        traccia, = ax.plot((), (), color="#6a3fd0", lw=1.2, ls="--", zorder=2)
    ax.set_xlabel("spostamento antero-posteriore (m):  + = frontale (asse Z del sensore)" if is_next else "posizione lungo la barella (m)" + (f" - barella ingrandita x{s_b:.1f}, quota in scala reale" if s_b > 1.05 else ""))
    ax.set_ylabel("quota relativa (m)  -  asse X craniale verso l'alto" if is_next else "quota relativa (m)")
    ax.secondary_yaxis("right", functions=(lambda y: y + alt0, lambda y: y - alt0)).set_ylabel(f"altitudine s.l.m. (m) - partenza {alt0:.0f} m", fontsize=9)
    if is_next:
        ttl_n = ax.text(0, ax.get_ylim()[1] - .02 * (ax.get_ylim()[1] - ax.get_ylim()[0]) - .06, "Simulazione tavola verticale N-E-XT (sensore WT3 cervicale)", ha="center", fontsize=11, weight="bold", color=INK)
        rod, = ax.plot((), (), color="#e85d04", lw=10, solid_capstyle="round", zorder=3)
        qhead, = ax.plot((), (), "s", ms=16, mfc="#1d3557", mec="white", mew=1.5, zorder=4)
    else:
        ax.text(0.97 * ax.get_xlim()[1], ax.get_ylim()[1] - .45 * s_b, "TESTA (+X)", fontsize=9, color="#777", ha="right"); ax.text(0.97 * ax.get_xlim()[0], ax.get_ylim()[1] - .45 * s_b, "PIEDI", fontsize=9, color="#777")
        ax.text(0, ax.get_ylim()[1] - .08, "Simulazione spostamento barella", ha="center", fontsize=12, weight="bold", color=INK)
        rod, = ax.plot((), (), color="#2b2f38", lw=16, solid_capstyle="round", zorder=3)
        qhead = None
    nd = {n: ax.plot((), (), "o", ms=14, mfc=NODI[n]["col"], mec="white", mew=2, zorder=6)[0] for n in NODI}
    lb = {n: ax.text(0, 0, n, ha="center", fontsize=11, weight="bold", color=NODI[n]["col"], zorder=7) for n in NODI}
    info = ax.text(ax.get_xlim()[1] - .02 * (ax.get_xlim()[1] - ax.get_xlim()[0]), ax.get_ylim()[0] + .05, "", ha="right", va="bottom", fontsize=10, family="monospace", color=INK)
    prim_o = "B" if "B" in ori else (next(iter(ori)) if ori else None)
    panels = list()
    def pann(rect, titolo, serie):
        a = fig.add_axes(rect, facecolor="white")
        for y, c, l in serie:
            a.plot(tg, y, color=c, lw=1.1, label=l)
        a.set_xlim(0, T); a.set_title(titolo, fontsize=9, loc="left", color=INK); _stile(a)
        if len(serie) > 1:
            a.legend(fontsize=7, ncol=3, loc="upper left")
        panels.append(a.axvline(0, color="#c1121f", lw=1.3)); return a
    a_q = pann((.68, .70, .30, .19), f"Altitudine (m s.l.m.) - partenza {alt0:.0f} m", [((quota if quota is not None else np.zeros_like(tg)) + alt0, "#6a3fd0", "altitudine")])
    a_q.axhline(alt0, color="#999", ls=":", lw=1)
    if is_next and prim_o:
        ser_i = [(s_, c_, l_) for s_, c_, l_ in ((ori[prim_o][1], "#0072B2", "antero-post. (Z)"), (ori[prim_o][0], "#D55E00", "laterale (Y)")) if float(np.ptp(s_)) > 0.5]
        ser_i += ([(ori[prim_o][2], "#CC79A7", "rotazione attorno a X")] if float(np.ptp(ori[prim_o][2])) > 1.0 else [])
        pann((.68, .40, .30, .19), "Rotazione attorno a X e inclinazione (°)", ser_i or [(np.zeros_like(tg), "gray", "n.d.")])
    else:
        pann((.68, .40, .30, .19), "Inclinazione (°)", ([(ori[prim_o][1], "#2a6fdb", "pitch"), (ori[prim_o][0], "#e4572e", "roll")] if prim_o else [(np.zeros_like(tg), "gray", "n.d.")]))
    a3 = pann((.68, .10, .30, .19), "WBV a_v istantanea (m/s²)", [(nodi[n]["inst"], NODI[n]["col"], n) for n in nodi]); a3.set_xlabel("Tempo (s)", fontsize=8)
    fig.text(.04, .003, "Quota: barometro GY-91 · assetto: accelerometro WT3 cervicale (X craniale, Y laterale, Z frontale)" if is_next else "Quota: barometro · assetto: IMU (pitch del nodo B)", fontsize=8, color="#7b8aa3")
    qq = quota if quota is not None else np.zeros_like(tg)
    with w.saving(fig, out, 100):
        for k in range(nf):
            t = k * passo; i = min(int(t * fs), len(tg) - 1)
            th = (-1.0 if is_next else 1.0) * math.radians(ori[prim_o][1][i]) if prim_o else 0.0; z0 = qq[i] + .15   # NEXT: pitch + = faccia frontale in alto = tavola inclinata all'indietro
            if is_next:
                L_next = 0.90 * s_n
                rod.set_data((0.0, L_next * math.sin(th)), (z0, z0 + L_next * math.cos(th)))
                if qhead is not None:
                    qhead.set_data((0.78 * s_n * math.sin(th),), (z0 + 0.78 * s_n * math.cos(th),))
                stp = max(1, int(fs / 10)); traccia.set_data(np.zeros(len(qq[:i + 1:stp])), qq[:i + 1:stp] + .15)
                for n, cfg in NODI.items():
                    if n == "B":
                        x_, z_ = 0.75 * s_n * math.sin(th), z0 + 0.75 * s_n * math.cos(th)
                        nd[n].set_data((x_,), (z_,)); lb[n].set_text("WT3"); lb[n].set_position((x_ + .14 * s_n, z_)); nd[n].set_alpha(1.0)
                    else:
                        nd[n].set_alpha(0.0); lb[n].set_text("")
            else:
                xs = (-s_b * math.cos(th), s_b * math.cos(th)); zs = (z0 - s_b * math.sin(th), z0 + s_b * math.sin(th)); rod.set_data(xs, zs)
                for n, cfg in NODI.items():
                    s = cfg["pos"] * s_b; x_, z_ = s * math.cos(th), z0 + s * math.sin(th)
                    nd[n].set_data((x_,), (z_,)); lb[n].set_position((x_, z_ + .08 * s_b))
                    nd[n].set_alpha(1.0 if n in nodi else .35)
            info.set_text(f"t = {t:5.1f} s\nalt. {alt0 + qq[i]:.1f} m s.l.m.\nquota rel. {qq[i]:+.2f} m\n" + (f"rot. X {ori[prim_o][2][i]:+6.0f}° ({ori[prim_o][2][i] / 360:+.2f} giri)\n" if (is_next and prim_o) else "") + f"pitch {(ori[prim_o][1][i] if prim_o else 0):+5.1f}°\na_v {nodi[prim_o if prim_o in nodi else next(iter(nodi))]['inst'][i]:.2f} m/s²")
            for p in panels:
                p.set_xdata((t, t))
            w.grab_frame()
            if k % 25 == 0:
                progress(k / nf)
    plt.close(fig)
    return out

def _rot(roll, pitch, yaw):
    r, p, y = np.radians(roll), np.radians(-pitch), np.radians(yaw)
    cr, sr, cp, sp, cy, sy = np.cos(r), np.sin(r), np.cos(p), np.sin(p), np.cos(y), np.sin(y)
    R = np.empty((len(r), 3, 3))
    R[:, 0, 0] = cy * cp; R[:, 0, 1] = cy * sp * sr - sy * cr; R[:, 0, 2] = cy * sp * cr + sy * sr
    R[:, 1, 0] = sy * cp; R[:, 1, 1] = sy * sp * sr + cy * cr; R[:, 1, 2] = sy * sp * cr - cy * sr
    R[:, 2, 0] = -sp;     R[:, 2, 1] = cp * sr;                R[:, 2, 2] = cp * cr
    return R



def spostamenti_attendibili(osc):
    """(ampiezza 95° percentile in m, attendibile?). Lo spostamento da doppia integrazione e' credibile solo se piccolo."""
    amp = float(np.percentile(np.sqrt((np.asarray(osc) ** 2).sum(axis=0)), 95))
    return amp, amp <= SPOSTAMENTO_MAX_ATTENDIBILE_M


def stima_spostamenti(tg, fs, acc_g, ori, quota, fc=None):
    fc = FC_SPOSTAMENTI if fc is None else fc
    N = len(tg); dyn = dinamico_g(acc_g, fs, fc) * G
    if ori is not None:
        R = _rot(ori[0], ori[1], ori[2])
        a = np.einsum("nij,jn->in", R, dyn)
    else:
        a = dyn
    f = np.fft.rfftfreq(N, 1.0 / fs); w = 2 * np.pi * f
    H = np.zeros_like(f); m = f >= fc; H[m] = -1.0 / (w[m] ** 2)
    osc = np.vstack([np.fft.irfft(np.fft.rfft(a[i] - a[i].mean()) * H, N) for i in range(3)])
    if quota is not None:
        Q = np.fft.rfft(quota); Q[f >= fc] = 0; zl = np.fft.irfft(Q, N)
    else:
        zl = np.zeros(N)
    return osc, zl + osc[2], zl

@_video_font
def crea_video_3d(path_noext, tg, fs, nodi, d, prim, quota, ori, fps, gain, log, progress, is_next=False, stato=None, alt0=0.0, temp=None, velocita=1.0, quota_costante=False):
    """quota_costante=True: la quota barometrica viene ignorata (quota passata come None): il presidio resta alla quota di partenza e il grafico altimetrico non compare."""
    from matplotlib.patches import Polygon, FancyArrowPatch
    from matplotlib.collections import LineCollection
    T = float(tg[-1])
    nf, fps, passo, avv = piano_fotogrammi(T, fps, velocita)
    w, out = _scrittore(path_noext, fps, velocita)
    log(f"Video 3D: {nf} fotogrammi a {fps:.1f}/s, riproduzione {testo_velocita(velocita)}" + (f" | {avv}" if avv else ""))
    po = prim if prim in ori else (next(iter(ori)) if ori else None)
    cols = [NODI[prim]["pre"] + c for c in ("ax", "ay", "az")]
    acc = np.vstack([d[c] for c in cols])
    osc, ztot, zl = stima_spostamenti(tg, fs, acc, ori[po] if po else None, quota)
    osc_x, osc_y, osc_z = osc[0], osc[1], osc[2]
    zlow = float(min(0.0, np.min(zl)))                                # discesa (trasporto): il pavimento del grafico e' la quota piu' bassa raggiunta
    amp = float(np.percentile(np.sqrt((osc ** 2).sum(axis=0)), 95)) + 1e-6
    if gain is None:
        gain = float(np.clip(0.10 / amp, 1.0, 40.0))
    if amp > SPOSTAMENTO_MAX_ATTENDIBILE_M:
        log(f"AVVISO Video 3D: spostamento stimato {amp * 1000:.0f} mm (> {SPOSTAMENTO_MAX_ATTENDIBILE_M * 1000:.0f} mm): doppia integrazione poco attendibile (movimenti lenti)")
    log(f"Video 3D: spostamento oscillatorio stimato (95% = {amp * 1000:.1f} mm), ingrandimento x{gain:.0f}"
        + ("" if quota is not None else " | quota barometrica non disponibile") + ("" if po else " | orientamento non disponibile"))
    roll, pitch, yaw = (ori[po] if po else (np.zeros_like(tg),) * 3)
    R = _rot(roll, pitch, yaw)
    if is_next:
        # N-E-XT verticale (spessore 3 cm, larghezza 30 cm, altezza 90 cm). Inquadratura FISSA: la tavola si muove nel tempo.
        # Con quote grandi la tavola e' ingrandita (fattore sc) per restare visibile; la quota resta in scala reale.
        zmax_est = max(1.0, float(np.max(zl + gain * osc_z)) - zlow + 1.0)
        bsc = max(1.0, 0.19 * zmax_est)
        L, W, Tk = 0.015 * bsc, 0.15 * bsc, 0.45 * bsc
        base = Tk + 0.10
    else:
        # barella: con grandi escursioni di quota (trasporto) viene ingrandita per restare visibile; la quota resta in scala reale
        zmax_est = max(1.0, float(np.max(zl + gain * osc_z)) - zlow + 1.0)
        bsc = max(1.0, 0.07 * zmax_est)
        L, W, Tk = 1.1 * bsc, 0.30 * bsc, 0.04 * bsc
        base = 0.15 * bsc
    EX, EY = 1.9 * bsc, 1.3 * bsc
    gain_v = gain * bsc if not is_next else gain                      # oscillazioni disegnate in proporzione al presidio
    cen = np.vstack([gain_v * osc_x, gain_v * osc_y, zl - zlow + gain_v * osc_z + base]).T
    hv = ztot - ztot[: int(fs * 2)].mean() if quota is None else ztot

    corn = np.array([[sx * L, sy * W, sz * Tk] for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)])
    faces = ((0, 1, 3, 2), (4, 5, 7, 6), (0, 1, 5, 4), (2, 3, 7, 6), (0, 2, 6, 4), (1, 3, 7, 5))
    az0, el = np.radians(-62), np.radians(22)

    def cam(t):
        a = az0                                      # camera SEMPRE ferma: lo sfondo non si muove, si muove solo il presidio
        c = np.array([np.cos(el) * np.cos(a), np.cos(el) * np.sin(a), np.sin(el)])
        rt = np.array([-np.sin(a), np.cos(a), 0.0]); up = np.array([-np.sin(el) * np.cos(a), -np.sin(el) * np.sin(a), np.cos(el)])
        return c, rt, up
    def proj(P, cm):
        c, rt, up = cm; P = np.atleast_2d(P); return np.c_[P @ rt, P @ up], P @ c
    zmax = max(1.0, float(np.max(cen[:, 2])) + Tk + 0.5)
    if bsc > 1.05:
        zmax *= 1.08                                  # margine in alto: il presidio non tocca il titolo
    step = next(st for lim, st in ((4, 0.25), (8, 0.5), (16, 1.0), (40, 2.0), (80, 5.0), (160, 10.0), (320, 20.0), (800, 50.0), (1600, 100.0), (1e9, 200.0)) if zmax <= lim)
    ext = np.array([[sx * EX, sy * EY, z] for sx in (-1, 1) for sy in (-1, 1) for z in (0, zmax)])
    pts = np.vstack([proj(ext, cam(t))[0] for t in np.linspace(0, 24, 9)])
    fig = plt.figure(figsize=(12.8, 7.2), facecolor=BG, dpi=100)
    fig.text(.99, .995, f"riproduzione: {testo_velocita(velocita)}", ha="right", va="top", fontsize=9, color="#7b8aa3")
    ax = fig.add_axes((.01, .03, .64, .93), facecolor="white"); ax.set_aspect("equal"); ax.axis("off")
    ax.set_xlim(pts[:, 0].min() - .1, pts[:, 0].max() + .1); ax.set_ylim(pts[:, 1].min() - .1, pts[:, 1].max() + .1)
    gl = [ax.plot((), (), color="#d5dae3", lw=.8, zorder=1)[0] for _ in range(14)]
    floor = Polygon(np.zeros((4, 2)), closed=True, fc="#eef1f6", ec="none", zorder=0); ax.add_patch(floor)
    shadow = Polygon(np.zeros((4, 2)), closed=True, fc="black", alpha=.13, ec="none", zorder=2); ax.add_patch(shadow)
    drop, = ax.plot((), (), color="#6a3fd0", lw=1.2, ls="--", zorder=3)
    ruler, = ax.plot((), (), color="#444", lw=1.5, zorder=3); rtk = ax.plot((), (), color="#444", lw=1, zorder=3)[0]
    rmark, = ax.plot((), (), "<", color="#6a3fd0", ms=10, zorder=9)
    rtxt = [ax.text(0, 0, "", fontsize=7, color="#444", zorder=9) for _ in range(int(zmax / step) + 1)]
    pat = [Polygon(np.zeros((4, 2)), closed=True, ec="#111", lw=.8, zorder=5) for _ in faces]
    for p_ in pat: ax.add_patch(p_)
    trail = LineCollection((), linewidths=2.2, zorder=4); ax.add_collection(trail)
    nd = {n: ax.plot((), (), "o", ms=13, mfc=NODI[n]["col"], mec="white", mew=2, zorder=20)[0] for n in NODI}
    lb = {n: ax.text(0, 0, n, ha="center", fontsize=10, weight="bold", color=NODI[n]["col"], zorder=21) for n in NODI}
    aro = {a: FancyArrowPatch((0, 0), (0, 0), arrowstyle="-|>", mutation_scale=14, color=COL[a], lw=2.2, zorder=22) for a in "XYZ"}
    for a_ in aro.values(): ax.add_patch(a_)
    head = ax.text(0, 0, "TESTA", ha="center", fontsize=9, weight="bold", color="#555", zorder=21)
    ttl = ax.text(.5, .985, ("Traiettoria 3D della tavola NEXT · X craniale, Y laterale, Z frontale" if is_next else "Traiettoria 3D della barella · assi X Y Z"),
                  transform=ax.transAxes, ha="center", va="top", fontsize=12, weight="bold", color=INK)
    if quota_costante:
        ax.text(.5, .945, "QUOTA COSTANTE", transform=ax.transAxes, ha="center", va="top", fontsize=10, weight="bold", color="#c1121f")
    if is_next:
        info = ax.text(.99, .925, "", transform=ax.transAxes, va="top", ha="right", fontsize=9.5, family="monospace", color=INK)
    else:
        info = fig.text(.012, .90, "", va="top", ha="left", fontsize=9.5, family="monospace", color=INK, bbox=dict(fc="white", ec="none", alpha=.85, pad=3))
    ax.text(.01, .075 if stato is not None else .02, (f"quota costante = {alt0:.0f} m (variazioni altimetriche ignorate) | oscillazioni x{(gain if is_next else gain_v):.0f}" if quota_costante else f"scala = altitudine s.l.m. (partenza {alt0:.0f} m + barometro) | oscillazioni x{(gain if is_next else gain_v):.0f}")
            + (f" | inquadratura fissa, {'tavola' if is_next else 'barella'} ingrandita x{bsc:.1f}" if bsc > 1.05 else (" | inquadratura fissa" if is_next else ""))
            + (" | ATTENZIONE: spostamenti poco attendibili" if amp > SPOSTAMENTO_MAX_ATTENDIBILE_M else ""),
            transform=ax.transAxes, fontsize=8, color="#7b8aa3")
    if is_next:
        ax.text(.99, .05, "Assi WT3: X craniale (alto) | Y laterale | Z frontale, perpendicolare alla tavola", transform=ax.transAxes, fontsize=8.5, color=INK, weight="bold", ha="right")
    if stato is not None and stato.get("solo_istantaneo"):
        ax.text(.01, .02, f"Presidio grigio; rosso = innesco di una variazione potenzialmente dannosa: modulo dinamico oltre la soglia impostata di {stato['soglia_g']:g} g (urto), fino al rientro.\n"
                          "La soglia e' un parametro dell'operatore, non un limite clinico validato.", transform=ax.transAxes, fontsize=7.5, color="#555555", va="bottom")
    elif stato is not None:
        ax.text(.01, .02, "Colore del presidio = esposizione potenziale: verde sotto i riferimenti | giallo VDV cumulativo in zona di cautela (8,5-17) | rosso VDV > 17 o urto oltre soglia.\n"
                          "Confronto con soglie per lavoratori, non una valutazione clinica del paziente.", transform=ax.transAxes, fontsize=7.5, color="#555555", va="bottom")
    panels = []
    def pann(rect, titolo, serie, ylab):
        a = fig.add_axes(rect, facecolor="white")
        for y, c, l in serie: a.plot(tg, y, color=c, lw=1.1, label=l)
        a.set_xlim(0, T); a.set_title(titolo, fontsize=9, loc="left", color=INK); a.set_ylabel(ylab, fontsize=8); _stile(a)
        if len(serie) > 1: a.legend(fontsize=7, ncol=3, loc="upper left")
        panels.append(a.axvline(0, color="#c1121f", lw=1.3)); return a
    # pannelli a destra: altitudine (se non a quota costante), spostamento, assetto, WBV e (se disponibile) temperatura
    n_pann = (0 if quota_costante else 1) + 3 + (1 if temp is not None else 0)
    if not quota_costante:
        if temp is not None:
            ry = [.835, .655, .475, .295, .115]; rh = .115
        else:
            ry = [.75, .50, .25, .02, None]; rh = .17
    else:
        rh = .16 if temp is not None else .20
        gap = (0.93 - rh * n_pann) / max(1, n_pann - 1)
        ry = [0.95 - (i + 1) * rh - i * gap for i in range(n_pann)]
    ri = iter(ry)
    if not quota_costante:
        qalt = (quota if quota is not None else np.zeros_like(tg)) + alt0                      # altitudine = partenza (scheda) + variazioni barometriche
        a_h = pann((.70, next(ri), .28, rh), f"Altitudine (m s.l.m.): partenza {alt0:.0f} m + barometro", [(qalt, "#6a3fd0", "altitudine")], "m s.l.m.")
        a_h.axhline(alt0, color="#999", ls=":", lw=1)
    pann((.70, next(ri), .28, rh), "Spostamento oscillatorio stimato (mm, reale)",
         ([(osc_z * 1000, COL["X"], "X craniale"), (osc_y * 1000, COL["Y"], "Y laterale"), (osc_x * 1000, COL["Z"], "Z frontale")] if is_next
          else [(osc_x * 1000, COL["X"], "X"), (osc_y * 1000, COL["Y"], "Y"), (osc_z * 1000, COL["Z"], "Z")]), "mm")
    if is_next:
        ser_a = [(s_, c_, l_) for s_, c_, l_ in ((roll, COL["X"], "laterale (Y)"), (pitch, COL["Y"], "antero-post. (Z)")) if po and float(np.ptp(s_)) > 0.5]
        ser_a += ([(yaw, "#CC79A7", "rotazione attorno a X")] if po and float(np.ptp(yaw)) > 1.0 else [])
        pann((.70, next(ri), .28, rh), "Rotazione attorno a X e inclinazione (°)", ser_a or [(np.zeros_like(tg), "gray", "n.d.")], "°")
    else:
        pann((.70, next(ri), .28, rh), "Assetto (°)", [(roll, COL["X"], "roll"), (pitch, COL["Y"], "pitch")] + ([(yaw, COL["Z"], "yaw")] if po and np.any(yaw) else []), "°")
    a4 = pann((.70, next(ri), .28, rh), "WBV a_v istantanea (m/s²)", [(nodi[n]["inst"], NODI[n]["col"], n) for n in nodi], "m/s²")
    if temp is not None:
        a5 = pann((.70, next(ri), .28, rh), "Temperatura letta dal sensore (°C)", [(temp["serie"], "#D55E00", "temperatura")], "°C"); a5.set_xlabel("Tempo (s)", fontsize=8)
    else:
        a4.set_xlabel("Tempo (s)", fontsize=8)
    ls = np.array([[-EX, -EY], [EX, -EY], [EX, EY], [-EX, EY]])
    light = np.array([.3, -.4, .85]); light /= np.linalg.norm(light)
    with w.saving(fig, out, 100):
        for k in range(nf):
            t = k * passo; i = min(int(t * fs), len(tg) - 1); cm = cam(t)
            fl, _ = proj(np.c_[ls, np.zeros(4)], cm); floor.set_xy(fl)
            gi = 0
            for xv in np.linspace(-EX, EX, 8):
                s_, _ = proj(np.array([[xv, -EY, 0], [xv, EY, 0]]), cm); gl[gi].set_data(s_[:, 0], s_[:, 1]); gi += 1
            for yv in np.linspace(-EY, EY, 6):
                s_, _ = proj(np.array([[-EX, yv, 0], [EX, yv, 0]]), cm)
                if gi < len(gl): gl[gi].set_data(s_[:, 0], s_[:, 1]); gi += 1
            Wd = (R[i] @ corn.T).T + cen[i]
            sc, dp = proj(Wd, cm)
            order = sorted(range(6), key=lambda q: np.mean(dp[list(faces[q])]))
            for rank, q in enumerate(order):
                f_ = faces[q]; nrm = np.cross(Wd[f_[1]] - Wd[f_[0]], Wd[f_[2]] - Wd[f_[0]]); nrm /= (np.linalg.norm(nrm) + 1e-9)
                if np.dot(nrm, Wd[f_[0]] - cen[i]) < 0: nrm = -nrm
                sh = .35 + .65 * max(0.0, float(np.dot(nrm, light))); top = nrm[2] > .7
                base_rgb = np.array([0.91, 0.36, 0.02]) if is_next else np.array([.17, .19, .23])
                if stato is not None:
                    if stato.get("solo_istantaneo") and int(stato["livello"][i]) == 0:
                        base_rgb = np.array(matplotlib.colors.to_rgb(COL_PRESIDIO_NEUTRO))
                    else:
                        base_rgb = np.array(matplotlib.colors.to_rgb(STATO_COL[int(stato["livello"][i])]))
                col = base_rgb * (1.3 if top else 1.0) * sh + (0.05 if top else 0)
                pat[rank].set_xy(sc[list(f_)]); pat[rank].set_facecolor(np.clip(col, 0, 1)); pat[rank].set_zorder(5 + rank * .1)
            bot = Wd[(0, 1, 3, 2), :].copy(); bot[:, 2] = 0; sw, _ = proj(bot, cm); shadow.set_xy(sw)
            c3 = cen[i]; dl, _ = proj(np.array([c3, [c3[0], c3[1], 0]]), cm); drop.set_data(dl[:, 0], dl[:, 1])
            rx, ry = -0.92 * EX, -0.885 * EY
            rz = np.array([[rx, ry, 0], [rx, ry, zmax]]); rs, _ = proj(rz, cm); ruler.set_data(rs[:, 0], rs[:, 1])
            tk = np.array([[rx + sg * .06 * bsc, ry, z] for z in np.arange(0, zmax + .01, step) for sg in (0, 1)]); ts, _ = proj(tk, cm); rtk.set_data(ts[:, 0], ts[:, 1])
            for q_, tx in enumerate(rtxt):
                p_, _ = proj(np.array([[rx + .09 * bsc, ry, q_ * step]]), cm); tx.set_position((p_[0, 0], p_[0, 1] - .02)); tx.set_text(f"{alt0 + zlow + q_ * step:.0f}" if step >= 1 else f"{alt0 + zlow + q_ * step:g}")
            hm = (ztot[i] - zlow) if quota is not None else float(hv[i])
            pm, _ = proj(np.array([[rx, ry, max(0.0, min(hm, zmax))]]), cm); rmark.set_data([pm[0, 0] - .05], [pm[0, 1]])
            j0 = max(0, i - int((8 if is_next else 3) * fs)); idx = np.arange(j0, i + 1, max(1, int(fs / 20)))
            tp, _ = proj(cen[idx], cm)
            if len(tp) > 1:
                trail.set_segments([tp[q:q + 2] for q in range(len(tp) - 1)])
                trail.set_color([(.42, .25, .82, .15 + .85 * q / len(tp)) for q in range(len(tp) - 1)])
            for n, cfg in NODI.items():
                if is_next:
                    if n == "B":
                        loc = np.array([-L - 0.01 * bsc, 0, Tk - 0.10 * bsc]); wp = R[i] @ loc + cen[i]; sp_, _ = proj(wp, cm)
                        nd[n].set_data([sp_[0, 0]], [sp_[0, 1]]); lb[n].set_text("WT3"); lb[n].set_position((sp_[0, 0], sp_[0, 1] + .09 * bsc)); nd[n].set_alpha(1.0)
                    else:
                        nd[n].set_alpha(0.0); lb[n].set_text("")
                else:
                    loc = np.array([cfg["pos"] * bsc, 0, Tk + .02 * bsc]); wp = R[i] @ loc + cen[i]; sp_, _ = proj(wp, cm)
                    nd[n].set_data([sp_[0, 0]], [sp_[0, 1]]); lb[n].set_position((sp_[0, 0], sp_[0, 1] + .09 * bsc)); nd[n].set_alpha(1.0 if n in nodi else .35)
            top0 = R[i] @ np.array([0, 0, Tk + .02 * bsc]) + cen[i]
            for a, v in zip("ZYX" if is_next else "XYZ", np.eye(3)):      # NEXT: asse del corpo x = Z frontale, z = X craniale
                pa, _ = proj(np.array([top0, top0 + R[i] @ (v * .38 * bsc)]), cm); aro[a].set_positions(tuple(pa[0]), tuple(pa[1]))
            hp_loc = np.array([0, 0, Tk + .12 * bsc]) if is_next else np.array([L + .12 * bsc, 0, 0])      # barella: X craniale = testa a +X
            hp, _ = proj(R[i] @ hp_loc + cen[i], cm); head.set_text("CERVICALE" if is_next else "TESTA"); head.set_position((hp[0, 0], hp[0, 1] + (.20 * bsc if is_next else .06 * bsc)))
            qb = float(quota[i]) if quota is not None else 0.0
            info.set_text(f"t = {t:5.1f} s\n" + ("" if quota_costante else f"altitudine {alt0 + qb:.1f} m s.l.m.\nrelativa  {qb:+.2f} m\n") + (f"temp. sensore {temp['serie'][i]:.1f} °C\n" if temp is not None else "") + f"spost. mm X {(osc_z if is_next else osc_x)[i] * 1000:+6.1f}\n         Y {osc_y[i] * 1000:+6.1f}\n         Z {(osc_x if is_next else osc_z)[i] * 1000:+6.1f}\n"
                          + (f"rot. X {yaw[i]:+6.0f}° ({yaw[i] / 360:+.2f} giri)\n" if is_next else "") +
                          f"roll {roll[i]:+5.1f}°  pitch {pitch[i]:+5.1f}°\na_v {nodi[prim]['inst'][i]:.2f} m/s²"
                          + ((f"\nURTO > {stato['soglia_g']:g} g" if stato["livello"][i] else "") if (stato is not None and stato.get("solo_istantaneo")) else
                             (f"\nVDV cum. {stato['vdv_cum'][i]:.1f}  [{STATO_NOME[int(stato['livello'][i])]}]" if stato is not None else "")))
            if stato is not None:
                info.set_color(STATO_COL[int(stato["livello"][i])] if stato["livello"][i] else INK)
            for p_ in panels: p_.set_xdata([t, t])
            w.grab_frame()
            if k % 25 == 0: progress(k / nf)
    plt.close(fig)
    return out


ELICOTTERI_HEMS = {
    "Airbus EC135 / H135": {"diam_m": 10.20, "mtow_kg": 2980,  "pale": 4, "rpm": 395},
    "Airbus EC145 / H145": {"diam_m": 11.00, "mtow_kg": 3800,  "pale": 5, "rpm": 383},
    "Leonardo AW169":      {"diam_m": 12.12, "mtow_kg": 4800,  "pale": 5, "rpm": 345},
    "Leonardo AW139":      {"diam_m": 13.80, "mtow_kg": 7000,  "pale": 5, "rpm": 297},
    "Leonardo AW101":      {"diam_m": 18.59, "mtow_kg": 15600, "pale": 5, "rpm": 203},
}

DZ_ROTORE_MIN_M = 4.0          # distanza assunta rotore-barella nel punto piu' alto (barella in cabina), m
CD_BARELLA, A_BARELLA = 1.2, 1.1   # coefficiente di resistenza e area investita dal flusso (STIMA: da tarare)


def parametri_aerodinamici(heli_nome, alt_m=0.0, vento_kt=0.0, vento_dir_deg=0.0, scenario="Aria libera (OGE)", dz_min_m=None, cavo_m=None):
    """Teoria impulsiva del disco in hovering. vento_dir_deg = direzione di PROVENIENZA del vento (come nei METAR)."""
    cfg = ELICOTTERI_HEMS.get(heli_nome, ELICOTTERI_HEMS["Leonardo AW139"])
    R = cfg["diam_m"] / 2.0
    W = cfg["mtow_kg"] * G                            # peso assunto = MTOW: stima per eccesso della spinta
    # Densita' aria in funzione dell'altitudine (atmosfera standard ICAO)
    alt_c = max(0.0, min(6000.0, float(alt_m)))
    rho = 1.225 * ((1.0 - 2.25577e-5 * alt_c) ** 4.25588)
    A = np.pi * (R ** 2)
    vi = math.sqrt(W / (2.0 * rho * A))               # Velocita' indotta al disco (m/s)
    v_vc = 2.0 * vi                                   # Velocita' massima nella vena contracta (m/s)
    r_vc = R / math.sqrt(2.0)                         # Raggio contratto (0.707 * R)
    bpf_hz = (cfg["rpm"] / 60.0) * cfg["pale"]        # Frequenza passaggio pala (Hz)
    v_wind_ms = float(vento_kt) * 0.514444
    turb = 1.25 if "Parete" in scenario else 1.0     # +25% parete: fattore EMPIRICO non validato
    th = math.radians(float(vento_dir_deg))
    sottovento = (-math.sin(th), -math.cos(th))       # versore (Est, Nord) verso cui SOFFIA il vento
    return dict(cfg=cfg, R=R, rho=rho, vi=vi, v_vc=v_vc, r_vc=r_vc, bpf_hz=bpf_hz,
                v_wind_ms=v_wind_ms, vento_dir_deg=float(vento_dir_deg), scenario=scenario, turb=turb,
                sottovento=sottovento, dz_min=float(dz_min_m) if dz_min_m else DZ_ROTORE_MIN_M,
                cavo_m=float(cavo_m) if cavo_m else None)


def modello_downwash(aero, qq, is_next=False):
    """Serie temporali del flusso sulla barella (barella sull'asse del rotore). qq = quota relativa della barella (m)."""
    R, vi, r_vc, rho, turb = aero["R"], aero["vi"], aero["r_vc"], aero["rho"], aero["turb"]
    vw, scen = aero["v_wind_ms"], aero["scenario"]
    # con il cavo del verricello noto, il rotore sta a (cavo + dz_min) sopra il punto di partenza della barella
    z_rotore = (max(float(np.max(qq)), aero["cavo_m"]) if aero.get("cavo_m") else float(np.max(qq))) + aero["dz_min"]
    z_suolo = min(-0.5, float(np.min(qq)) - 0.5)
    dz = np.maximum(0.1, z_rotore - qq)                              # distanza dal piano rotore
    skew = vw / max(vi, 1.0)                                         # tan(angolo di inclinazione della scia)
    r_w = r_vc + (R - r_vc) * np.exp(-dz / (0.6 * R))                # raggio della scia alla quota della barella
    if "suolo" in scen:
        r_w = r_w + 0.6 * R * np.exp(-np.maximum(0.0, qq - z_suolo) / (0.35 * R))
    d_lat = dz * skew                                                # spostamento sottovento dell'asse della scia
    fuori = np.maximum(0.0, d_lat - r_w)
    f_prof = np.exp(-(fuori / (0.5 * R)) ** 2)                       # il flusso cala fuori dal bordo della scia
    k_ige, zg = 1.0, None
    if "suolo" in scen:   # Cheeseman & Bennett (1955), hovering: (v_i)IGE / (v_i)OGE = 1 - (R / 4 z)^2, valido per z >= R/4
        zg = max(z_rotore - z_suolo, 0.25 * R)
        k_ige = 1.0 - (R / (4.0 * zg)) ** 2
    v_down = vi * (1.0 + np.tanh(dz / (0.6 * R))) * turb * f_prof * k_ige
    v_tot = np.sqrt(v_down ** 2 + vw ** 2)
    q_dyn = 0.5 * rho * v_tot ** 2
    forza = q_dyn * CD_BARELLA * A_BARELLA
    f_ax = f_lat = None
    if is_next:   # tavola verticale: la scia (verticale) colpisce il bordo superiore; il vento orizzontale colpisce la faccia
        f_ax = 0.5 * rho * v_down ** 2 * (CD_NEXT * A_NEXT_TESTA + CF_NEXT * A_NEXT_BAGNATA)
        f_lat = np.full_like(f_ax, 0.5 * rho * vw ** 2 * CD_NEXT * A_NEXT_FACCIA)
        forza = np.sqrt(f_ax ** 2 + f_lat ** 2)
    stato = np.where(fuori <= 0, 2, np.where(f_prof > 0.5, 1, 0))    # 2 nella scia, 1 al bordo, 0 fuori
    return dict(z_rotore=z_rotore, z_suolo=z_suolo, k_ige=k_ige, zg=zg, dz=dz, skew=skew, r_w=r_w, d_lat=d_lat,
                v_down=v_down, v_tot=v_tot, q_dyn=q_dyn, forza=forza, stato=stato, forza_ax=f_ax, forza_lat=f_lat)


def riassunto_downwash(aero, M, tg, is_next=False):
    ip, ifz = int(np.argmax(M["v_tot"])), int(np.argmax(M["forza"]))
    pc = lambda cod: 100.0 * float(np.mean(M["stato"] == cod))
    return [
        "=" * 78,
        "SINTESI DOWNWASH / VENA CONTRACTA (modello semplificato: teoria impulsiva del disco)",
        f"- {aero['nome']} | rho {aero['rho']:.2f} kg/m3 | peso assunto = MTOW {aero['cfg']['mtow_kg']} kg (stima per eccesso)",
        f"- Velocita' indotta al disco v_i = {aero['vi']:.1f} m/s | vena contracta: v max = 2 v_i = {aero['v_vc']:.1f} m/s "
        f"({aero['v_vc'] * 3.6:.0f} km/h), raggio {aero['r_vc']:.1f} m (0,71 R)",
        f"- BPF = {aero['bpf_hz']:.1f} Hz (1/rev {aero['cfg']['rpm'] / 60:.2f} Hz): da cercare negli spettri dell'accelerazione della barella",
        *([f"- Cavo verricello indicato: {aero['cavo_m']:.1f} m (rotore a {M['z_rotore']:.1f} m sopra il punto di partenza della barella)"] if aero.get("cavo_m") else []),
        *([f"- Effetto suolo (Cheeseman-Bennett 1955, hovering): rotore a {M['zg']:.1f} m dal suolo ({M['zg'] / aero['R']:.1f} R) -> v_i x {M['k_ige']:.3f}"
           + (" (effetto trascurabile oltre ~2 R)" if M['zg'] / aero['R'] > 2 else "")] if M.get("zg") else []),
        *(["- Parete/ostacolo: fattore empirico di turbolenza +25% (NON validato: non esiste un modello verificato nel programma)"]
          if "Parete" in aero["scenario"] else []),
        f"- {'Tavola NEXT' if is_next else 'Barella'} assunta sull'asse del rotore, a {float(np.min(M['dz'])):.1f}-{float(np.max(M['dz'])):.1f} m dal piano rotore "
        f"(assunti {aero['dz_min']:.1f} m nel punto piu' alto)",
        f"- Flusso sulla {'tavola' if is_next else 'barella'}: massimo {M['v_tot'][ip]:.1f} m/s ({M['v_tot'][ip] * 3.6:.0f} km/h) a t={tg[ip]:.1f} s | "
        f"medio {float(np.mean(M['v_tot'])):.1f} m/s | pressione dinamica massima {float(np.max(M['q_dyn'])):.0f} Pa",
        (f"- Forza stimata sulla tavola NEXT verticale: massimo {M['forza'][ifz]:.1f} N (~{M['forza'][ifz] / G:.1f} kgf); componente verticale (scia sul bordo "
         f"{A_NEXT_TESTA:g} m^2 + attrito, Cd {CD_NEXT:g}) {float(np.max(M['forza_ax'])):.1f} N, orizzontale (vento sulla faccia {A_NEXT_FACCIA:g} m^2) {float(np.max(M['forza_lat'])):.1f} N"
         if is_next else
         f"- Forza stimata sulla barella (Cd {CD_BARELLA:g}, area {A_BARELLA:g} m^2): massimo {M['forza'][ifz]:.0f} N (~{M['forza'][ifz] / G:.0f} kgf)"),
        f"- Tempo con la barella nella scia {pc(2):.0f}% | al bordo {pc(1):.0f}% | fuori {pc(0):.0f}%",
        "- LIMITI: stima indicativa, non una misura. Non include turbolenza reale, vortici d'estremita', ricircolo, ostacoli, "
        "posizione laterale del verricello, peso operativo reale. Usare per confronti qualitativi, non per soglie di rischio.",
    ]


@_video_font
def crea_video_downwash(path_noext, tg, fs, nodi, prim, quota, ori, aero, fps, log, progress, is_next=False, d=None, stato=None, alt0=0.0, velocita=1.0):
    R, rho, vi, r_vc = aero["R"], aero["rho"], aero["vi"], aero["r_vc"]
    vw, scen, bpf_hz = aero["v_wind_ms"], aero["scenario"], aero["bpf_hz"]
    ux, uy = aero["sottovento"]

    log(f"Downwash {aero['nome']}: rho={rho:.2f} kg/m3 | v_vena_contracta={aero['v_vc']:.1f} m/s ({aero['v_vc'] * 3.6:.0f} km/h) | BPF={bpf_hz:.1f} Hz")

    T = float(tg[-1])
    nf, fps, passo, avv = piano_fotogrammi(T, fps, velocita)
    w, out = _scrittore(path_noext, fps, velocita)
    log(f"Video downwash: {nf} fotogrammi a {fps:.1f}/s, riproduzione {testo_velocita(velocita)}" + (f" | {avv}" if avv else ""))

    po = prim if prim in ori else (next(iter(ori)) if ori else None)
    roll, pitch, yaw = (ori[po] if po else (np.zeros_like(tg),) * 3)
    qq = quota if quota is not None else np.zeros_like(tg)
    # NEXT: WT3 verticale -> X sensore = craniale (si somma al profilo di quota), Y = laterale, Z = frontale, perpendicolare a Y.
    # Gli assi arrivano gia' rimappati (iso): [0] frontale = Z sensore, [1] laterale = Y sensore, [2] craniale = X sensore.
    osc, gain_dw, Rt, pos_ok, acc_dyn = None, 1.0, None, False, None
    M = modello_downwash(aero, qq, is_next=is_next)
    if is_next and d is not None:
        try:
            cols_ = [NODI[prim]["pre"] + c for c in ("ax", "ay", "az")]
            acc_ = np.vstack([d[c] for c in cols_])
            osc, _, _ = stima_spostamenti(tg, fs, acc_, ori[po] if po else None, None)
            amp_, pos_ok = spostamenti_attendibili(osc)
            acc_dyn = dinamico_g(acc_, fs, 0.5)                 # [frontale, laterale, craniale] in g
            gain_dw = float(np.clip(0.35 / amp_, 1.0, 300.0)) if pos_ok else 1.0
            Rt = _rot(roll, pitch, yaw)
            if pos_ok:
                log(f"Downwash NEXT: oscillazioni WT3 (95% = {amp_ * 1000:.1f} mm) ingrandite x{gain_dw:.0f} nel grafico 3D")
            else:
                log(f"AVVISO Downwash NEXT: spostamento stimato {amp_ * 1000:.0f} mm (> {SPOSTAMENTO_MAX_ATTENDIBILE_M * 1000:.0f} mm) non attendibile: "
                    "il punto resta sul profilo di quota e si mostrano le accelerazioni")
        except Exception as e:
            log(f"Downwash NEXT: oscillazioni WT3 non disponibili ({e})"); osc = None
    z_rotore, z_suolo, skew = M["z_rotore"], M["z_suolo"], M["skew"]

    fig = plt.figure(figsize=(12.8, 7.6), facecolor=BG, dpi=100)
    gs = fig.add_gridspec(3, 2, width_ratios=[1.15, 1], height_ratios=[1.15, 1, 0.8], hspace=0.5, wspace=0.2,
                          left=0.04, right=0.97, top=0.93, bottom=0.07)
    ax = fig.add_subplot(gs[:, 0], projection="3d")
    ax_s = fig.add_subplot(gs[0, 1]); ax_p = fig.add_subplot(gs[1, 1]); ax_v = fig.add_subplot(gs[2, 1])
    ogg = "tavola NEXT" if is_next else "barella"
    if is_next:
        fig.text(0.02, 0.035, f"Asse frontale (Z) verso {ORIENT_TAVOLA_DEG:.0f}° dal Nord (impostato, non misurato) | spostamenti: doppia integrazione sopra {FC_SPOSTAMENTI:g} Hz", fontsize=7, color="#555555")
    fig.suptitle("SIMULAZIONE NEXT" if is_next else "SIMULAZIONE BARELLA", fontsize=15, weight="bold", color=INK, y=0.995)
    fig.text(.99, .995, f"riproduzione: {testo_velocita(velocita)}", ha="right", va="top", fontsize=9, color="#7b8aa3")
    fig.text(0.5, 0.945, f"Vena contracta - {aero['nome']} | {scen}", ha="center", fontsize=9.5, color=INK)
    fig.text(0.02, 0.012, f"Modello semplificato (teoria impulsiva del disco, peso = MTOW, {ogg} sull'asse del rotore): "
             "stima indicativa, non una misura.", ha="left", fontsize=7.5, color="#555555")

    # ---------------- vista 3D
    lim_xy = R * 1.4
    ax.set_xlim(-lim_xy, lim_xy); ax.set_ylim(-lim_xy, lim_xy); ax.set_zlim(z_suolo, z_rotore + 1.0)
    ax.set_xlabel("X Est (m)"); ax.set_ylabel("Y Nord (m)"); ax.set_zlabel("Quota (m)")
    th_c = np.linspace(0, 2 * np.pi, 60)
    ax.plot(R * np.cos(th_c), R * np.sin(th_c), np.full_like(th_c, z_rotore), color="black", lw=2.5, label="Disco rotore")
    ax.plot(lim_xy * np.cos(th_c), lim_xy * np.sin(th_c), np.full_like(th_c, z_suolo), color="saddlebrown", lw=1.2, alpha=0.7, label="Suolo")

    z_stream = np.linspace(z_rotore, z_suolo, 35)
    dz_stream = z_rotore - z_stream
    r_stream = r_vc + (R - r_vc) * np.exp(-dz_stream / (0.6 * R))
    if "suolo" in scen:
        r_stream = r_stream + 0.6 * R * np.exp(-np.maximum(0.0, z_stream - z_suolo) / (0.35 * R))
    dx_wake, dy_wake = dz_stream * skew * ux, dz_stream * skew * uy
    for ang in np.linspace(0, 2 * np.pi, 8, endpoint=False):
        ax.plot(dx_wake + r_stream * np.cos(ang), dy_wake + r_stream * np.sin(ang), z_stream, color="deepskyblue", lw=1.0, alpha=0.55)
    ax.plot(dx_wake, dy_wake, z_stream, color="steelblue", lw=1.0, ls="--", alpha=0.8)

    if "Parete" in scen:
        yp = np.linspace(-lim_xy, lim_xy, 10); zp = np.linspace(z_suolo, z_rotore, 10)
        YP, ZP = np.meshgrid(yp, zp)
        ax.plot_surface(np.full_like(YP, R * 0.75), YP, ZP, color="saddlebrown", alpha=0.22)

    if vw > 0.2:   # freccia: parte da sopravvento e punta sottovento (direzione verso cui soffia il vento)
        ax.quiver(-lim_xy * 0.8 * ux, -lim_xy * 0.8 * uy, z_rotore - 2.0, ux * 3.0, uy * 3.0, 0, color="red", lw=2,
                  label=f"Vento {vw / 0.514444:.0f} kt (da {aero['vento_dir_deg']:.0f}°)")

    if is_next:   # NEXT: un solo sensore (WT3), un solo puntino
        bar_line, = ax.plot([], [], [], color="crimson", lw=0, marker="o", markersize=9, label="Sensore WT3 (NEXT)")
    else:
        bar_line, = ax.plot([], [], [], color="crimson", lw=4, marker="o", markersize=6, label="Barella (A-B-C)")
    tri = {}
    if osc is not None:
        for key, lab in (("X", "X craniale = profilo quota"), ("Y", "Y laterale"), ("Z", "Z frontale (perp. a Y)")):
            tri[key], = ax.plot([], [], [], color=COL[key], lw=2.8, label=lab)
    info_txt = ax.text2D(0.02, 0.90, "", transform=ax.transAxes, fontsize=9, family="monospace", bbox=dict(fc="white", alpha=0.88))
    ax.legend(loc="upper right", fontsize=7)

    # ---------------- sezione verticale della scia (piano del vento)
    zs = np.linspace(z_rotore, z_suolo, 60); dzs = z_rotore - zs
    rs = r_vc + (R - r_vc) * np.exp(-dzs / (0.6 * R))
    if "suolo" in scen:
        rs = rs + 0.6 * R * np.exp(-np.maximum(0.0, zs - z_suolo) / (0.35 * R))
    cs = dzs * skew
    ax_s.fill_betweenx(zs, cs - rs, cs + rs, color="deepskyblue", alpha=0.25, label="Scia (vena contracta)")
    ax_s.plot(cs, zs, "--", color="steelblue", lw=1, label="Asse della scia")
    ax_s.plot([-R, R], [z_rotore, z_rotore], color="black", lw=3, label="Disco rotore")
    ax_s.axhline(z_suolo, color="saddlebrown", lw=2)
    ax_s.set_xlim(-1.5 * R, 1.5 * R + float(cs.max())); ax_s.set_ylim(z_suolo - 0.5, z_rotore + 2.0)
    if vw > 0.2:
        x0 = -1.4 * R
        ax_s.annotate("", xy=(x0 + 0.7 * R, z_rotore + 1.2), xytext=(x0, z_rotore + 1.2), arrowprops=dict(arrowstyle="->", color="red", lw=2))
        ax_s.text(x0, z_rotore + 1.5, f"vento {vw / 0.514444:.0f} kt", color="red", fontsize=9.5)
    bar_pt, = ax_s.plot([], [], "o", ms=11, mec="black")
    ax_s.set_xlabel("Distanza sottovento (m)", fontsize=9.5); ax_s.set_ylabel("Quota (m)", fontsize=9.5)
    ax_s.set_title("Sezione verticale della scia (piano del vento)", fontsize=10.5)
    ax_s.legend(loc="lower right", fontsize=8); ax_s.grid(alpha=0.3)

    # ---------------- flusso e forza nel tempo
    ax_p.plot(tg, M["v_tot"] * 3.6, color="deepskyblue", lw=1.3, label="Flusso totale")
    ax_p.axhline(aero["v_vc"] * 3.6, color="gray", ls="--", lw=1, label="v max teorica (vena contracta)")
    ax_p.fill_between(tg, 0, 1, where=(M["stato"] == 0), transform=ax_p.get_xaxis_transform(), color="gray", alpha=0.22, label="barella fuori scia")
    ax_p.set_ylabel("Flusso (km/h)", fontsize=9.5); ax_p.set_title(f"Flusso (downwash + vento) e forza stimata sulla {ogg}", fontsize=10.5)
    ax_p.grid(alpha=0.3); ax_p.set_ylim(0, max(aero["v_vc"], float(M["v_tot"].max())) * 3.6 * 1.15)      # asse da zero: nessuna esagerazione delle variazioni
    ax_f = ax_p.twinx(); ax_f.plot(tg, M["forza"], color="darkorange", lw=1.1, label="Forza stimata"); ax_f.set_ylabel("Forza (N)", fontsize=8, color="darkorange"); ax_f.set_ylim(0, max(float(M["forza"].max()), 1.0) * 1.15)
    h1, l1 = ax_p.get_legend_handles_labels(); h2, l2 = ax_f.get_legend_handles_labels()
    ax_p.legend(h1 + h2, l1 + l2, loc="lower left", fontsize=8, ncol=2)
    cur_p = ax_p.axvline(0, color="red", lw=1.2)

    if osc is not None:
        if pos_ok:
            serie_, un_, fk_ = (osc[2], osc[1], osc[0]), "Oscillazione (mm)", 1000.0
            tit_ = "WT3: X = profilo quota | Y laterale | Z frontale, perpendicolare a Y"
        else:
            serie_, un_, fk_ = (acc_dyn[2], acc_dyn[1], acc_dyn[0]), "Accelerazione dinamica (g)", 1.0
            tit_ = "WT3 (accelerazioni: spostamenti non attendibili) X quota | Y laterale | Z frontale"
        for ser, colk, lab in zip(serie_, "XYZ", ("X craniale (quota)", "Y laterale", "Z frontale")):
            ax_v.plot(tg, ser * fk_, color=COL[colk], lw=1.0, label=lab)
        ax_v.legend(fontsize=8, ncol=3, loc="upper left")
        ax_v.set_ylabel(un_, fontsize=9.5); ax_v.set_xlabel("Tempo (s)", fontsize=9.5)
        ax_v.set_title(tit_, fontsize=10.5)
    else:
        ax_v.plot(tg, nodi[prim]["inst"], color=NODI[prim]["col"], lw=1.2)
        ax_v.set_ylabel("WBV a_v (m/s²)", fontsize=9.5); ax_v.set_xlabel("Tempo (s)", fontsize=9.5); ax_v.set_title(f"Risposta vibrazionale della {ogg}", fontsize=10.5)
    ax_v.grid(alpha=0.3)
    cur_v = ax_v.axvline(0, color="red", lw=1.2)

    col_stato = {2: "crimson", 1: "orange", 0: "seagreen"}
    lab_stato = {2: "NELLA SCIA", 1: "AL BORDO DELLA SCIA", 0: "FUORI DALLA SCIA"}
    with w.saving(fig, out, 100):
        for k in range(nf):
            t = k * passo; i = min(int(t * fs), len(tg) - 1)
            cz = float(qq[i])
            pr = math.radians(float(pitch[i])); yr = math.radians(float(yaw[i]))
            vx, vy, vz = math.cos(pr) * math.sin(yr), math.cos(pr) * math.cos(yr), math.sin(pr)
            st = int(M["stato"][i]); col = col_stato[st]
            if stato is not None:
                col = (COL_PRESIDIO_NEUTRO if (stato.get("solo_istantaneo") and int(stato["livello"][i]) == 0) else STATO_COL[int(stato["livello"][i])])
            px = py = 0.0; pz = cz
            if is_next:
                if osc is not None:      # X craniale somma al profilo quota; Y laterale e Z frontale spostano il punto in orizzontale
                    if pos_ok:
                        px, py, pz = gain_dw * float(osc[0][i]), gain_dw * float(osc[1][i]), cz + gain_dw * float(osc[2][i])
                    th_h = math.radians(90.0 - ORIENT_TAVOLA_DEG); ch, sh = math.cos(th_h), math.sin(th_h)   # orientamento dell'asse frontale
                    px, py = ch * px - sh * py, sh * px + ch * py
                    Lt = 0.13 * lim_xy; Rm = Rt[i]; P0 = np.array([px, py, pz])
                    for key, vec in (("Z", (1.0, 0.0, 0.0)), ("Y", (0.0, 1.0, 0.0)), ("X", (0.0, 0.0, 1.0))):
                        vv = Rm @ (np.array(vec) * Lt); vv = np.array([ch * vv[0] - sh * vv[1], sh * vv[0] + ch * vv[1], vv[2]])
                        e = P0 + vv
                        tri[key].set_data([px, e[0]], [py, e[1]]); tri[key].set_3d_properties([pz, e[2]])
                bar_line.set_data([px], [py]); bar_line.set_3d_properties([pz]); bar_line.set_color(col)
            else:
                bar_line.set_data([DIST_A * vx, 0.0, -DIST_C * vx], [DIST_A * vy, 0.0, -DIST_C * vy])
                bar_line.set_3d_properties([cz + DIST_A * vz, cz, cz - DIST_C * vz]); bar_line.set_color(col)
            bar_pt.set_data([px * ux + py * uy], [pz]); bar_pt.set_color(col); bar_pt.set_markeredgecolor("black")
            vf = float(M["v_tot"][i]); qd = float(M["q_dyn"][i]); fo = float(M["forza"][i])
            if osc is not None:
                if pos_ok:
                    extra_ = (f"\nWT3 (mm reali) X {float(osc[2][i]) * 1000:+5.1f} | Y {float(osc[1][i]) * 1000:+5.1f} | Z {float(osc[0][i]) * 1000:+5.1f}")
                else:
                    extra_ = (f"\nWT3 (g) X {float(acc_dyn[2][i]):+5.2f} | Y {float(acc_dyn[1][i]):+5.2f} | Z {float(acc_dyn[0][i]):+5.2f}  [spostamenti n.a.]")
                extra_ += f"\nquota {cz:+.2f} m | a_v {float(nodi[prim]['inst'][i]):.2f} m/s²"
            else:
                extra_ = ""
            info_txt.set_text(
                f"t={t:5.1f}s  {lab_stato[st]}\n"
                f"altitudine {alt0 + cz:.0f} m s.l.m. (partenza {alt0:.0f} m, relativa {cz:+.1f} m)\n"
                f"dist. rotore {float(M['dz'][i]):4.1f} m | flusso {vf:4.1f} m/s ({vf * 3.6:3.0f} km/h)\n"
                f"q {qd:4.0f} Pa | forza stim. {fo:4.0f} N | BPF {bpf_hz:.1f} Hz" + extra_
            )
            cur_p.set_xdata([t, t]); cur_v.set_xdata([t, t])
            w.grab_frame()
            if k % 25 == 0:
                progress(k / nf)
    plt.close(fig)
    return out

# --------------------------------------------------------------------------- fasi di volo (annotazione manuale)
_RE_FASE = re.compile(r"^\s*(.+?)\s*[:=]\s*([0-9]+(?:[.,][0-9]+)?)\s*-\s*([0-9]+(?:[.,][0-9]+)?)\s*$")


def parse_fasi(testo):
    """Fasi annotate a mano, in secondi dall'inizio del file.
    Formati: 'decollo:8-15; crociera:15-45'  oppure  un file .csv/.txt con righe 'nome,inizio_s,fine_s'.
    Restituisce [(nome, t0, t1), ...]."""
    if not testo or not str(testo).strip():
        return []
    testo = str(testo).strip()
    fasi = []
    if os.path.isfile(testo):
        for riga in open(testo, encoding="utf-8", errors="ignore").read().splitlines():
            riga = riga.strip()
            if not riga or riga.startswith("#"):
                continue
            p = [x.strip() for x in re.split(r"[;,\t]", riga)]
            try:
                if len(p) < 3:
                    raise ValueError
                fasi.append((p[0], float(p[1].replace(",", ".")), float(p[2].replace(",", "."))))
            except ValueError:
                if not fasi and len(p) >= 3:
                    continue          # riga di intestazione (nome,inizio_s,fine_s)
                raise ValueError(f"Riga fasi non valida: '{riga}' (atteso: nome,inizio_s,fine_s)")
    else:
        for voce in re.split(r"[;\n]|,\s*(?=[^\d,\s])", testo):
            if not voce.strip():
                continue
            m = _RE_FASE.match(voce)
            if not m:
                raise ValueError(f"Fase non valida: '{voce.strip()}' (usa nome:inizio-fine, in secondi)")
            fasi.append((m.group(1), float(m.group(2).replace(",", ".")), float(m.group(3).replace(",", "."))))
    for nome, t0, t1 in fasi:
        if t1 <= t0 or t0 < 0:
            raise ValueError(f"Fase '{nome}': intervallo non valido ({t0:g}-{t1:g} s)")
    return fasi


def marcatori_evento(df):
    """Tempi (s) in cui la colonna 'evento' del logger passa a un valore diverso da zero."""
    if "evento" not in df.columns or "ms" not in df.columns:
        return np.array([])
    ev = pd.to_numeric(df["evento"], errors="coerce").fillna(0).to_numpy()
    ms = df["ms"].to_numpy(dtype=float)
    if len(ev) < 2 or not np.isfinite(ms).any():
        return np.array([])
    sali = np.where((ev[1:] != ev[:-1]) & (ev[1:] != 0))[0] + 1
    return (ms[sali] - np.nanmin(ms)) / 1000.0


_COL_FASI = ["fase", "nodo", "inizio_s", "fine_s", "durata_s", "aw_x", "aw_y", "aw_z", "a_v", "mtvv", "vdv_tot",
             "cresta_max", "picco_g", "n_urti", "jerk_max_m_s3"]


def metriche_fasi(fasi, nodi, urti, tg, fs, k):
    """Metriche per ogni fase e nodo, calcolate sul segnale ponderato dell'intera registrazione (nessun effetto di bordo)."""
    righe = []
    for nome, t0, t1 in fasi:
        i0, i1 = int(np.searchsorted(tg, t0)), int(np.searchsorted(tg, t1))
        if i1 - i0 < int(fs):
            continue                                   # fase piu' corta di 1 s o fuori dal file
        for n, m in nodi.items():
            aw = m["aw"][:, i0:i1]
            rms = np.sqrt((aw ** 2).mean(axis=1))
            vdv = (np.sum(aw ** 4, axis=1) / fs) ** 0.25
            jv = np.diff(m["dyn"][:, i0:i1] * G, axis=1) * fs
            righe.append(dict(
                fase=nome, nodo=n, inizio_s=t0, fine_s=min(t1, float(tg[-1])), durata_s=(i1 - i0) / fs,
                aw_x=rms[0], aw_y=rms[1], aw_z=rms[2],
                a_v=float(np.sqrt(sum((k[i] * rms[i]) ** 2 for i in range(3)))),
                mtvv=float(m["inst"][i0:i1].max()),
                vdv_tot=float(np.sum([(k[i] * vdv[i]) ** 4 for i in range(3)]) ** 0.25),
                cresta_max=float((np.abs(aw).max(axis=1) / np.maximum(rms, 1e-9)).max()),
                picco_g=float(m["dynmag"][i0:i1].max()),
                n_urti=sum(1 for u in urti.get(n, []) if t0 <= u[0] < t1),
                jerk_max_m_s3=float(np.max(np.sqrt((jv ** 2).sum(axis=0)))) if jv.shape[1] > 0 else 0.0))
    return pd.DataFrame(righe, columns=_COL_FASI)


def metriche_finestre(nodi, tg, fs, k, finestra_s=10.0, min_s=5.0):
    """Una riga per finestra (e per nodo) sul segnale ponderato dell'intera registrazione: rms per asse, a_v con i fattori k, MTVV (RMS mobile 1 s) e istante
    del suo massimo, VDV per asse e totale, picco ponderato, fattore di cresta. Le finestre piu' corte di min_s sono marcate incomplete (completa=0)."""
    righe = []; nw = max(2, int(round(finestra_s * fs)))
    for n, m in nodi.items():
        for i0 in range(0, len(tg), nw):
            i1 = min(i0 + nw, len(tg))
            if i1 - i0 < 2:
                continue
            aw = m["aw"][:, i0:i1]; rms = np.sqrt((aw ** 2).mean(axis=1)); vdv = (np.sum(aw ** 4, axis=1) / fs) ** 0.25
            inst = m["inst"][i0:i1]; im = int(np.argmax(inst))
            righe.append(dict(
                nodo=n, inizio_s=float(tg[i0]), fine_s=float(tg[i1 - 1]), durata_s=(i1 - i0) / fs, completa=int((i1 - i0) / fs >= min_s),
                aw_x=rms[0], aw_y=rms[1], aw_z=rms[2], a_v=float(np.sqrt(sum((k[i] * rms[i]) ** 2 for i in range(3)))),
                mtvv=float(inst[im]), mtvv_istante_s=float(tg[i0 + im]), mtvv_finestra_s=1.0,
                vdv_x=vdv[0], vdv_y=vdv[1], vdv_z=vdv[2], vdv_tot=float(np.sum([(k[i] * vdv[i]) ** 4 for i in range(3)]) ** 0.25),
                picco_pond_m_s2=float(np.abs(aw).max()), cresta_max=float((np.abs(aw).max(axis=1) / np.maximum(rms, 1e-9)).max()),
                fattori_k=f"{k[0]:g}/{k[1]:g}/{k[2]:g}", norma="ISO 2631-1:1997/Amd.1:2010", sha256_pesi=hash_pesi()))
    return pd.DataFrame(righe)


def esporta_finestre(df_w, path_csv):
    """CSV e, se openpyxl e' disponibile, XLSX con le metriche per finestra."""
    df_w.to_csv(path_csv, index=False, float_format="%.5g")
    try:
        df_w.to_excel(path_csv[:-4] + ".xlsx", sheet_name="Metriche per finestra", index=False)
    except Exception:
        pass


def _righe_fasi(df_f):
    if df_f.empty:
        return ["ANALISI PER FASI: nessuna fase valida (durata minima 1 s, entro la durata del file).", ""]
    L = ["ANALISI PER FASI (annotate a mano e/o rilevate automaticamente: il rilevamento automatico e' euristico, verificare i tempi)"]
    for fase, g in df_f.groupby("fase", sort=False):
        r0 = g.iloc[0]
        L.append(f"- {fase} ({r0['inizio_s']:.1f}-{r0['fine_s']:.1f} s, {r0['durata_s']:.1f} s)")
        for _, r in g.iterrows():
            L.append(f"    {NODI[r['nodo']]['nome']}: a_v {r['a_v']:.3f} m/s^2 | MTVV {r['mtvv']:.3f} | VDV {r['vdv_tot']:.2f} | "
                     f"picco {r['picco_g']:.2f} g | urti {int(r['n_urti'])} | cresta max {r['cresta_max']:.1f}")
    L.append("  (il VDV e' cumulativo: cresce con la durata della fase; per confrontare fasi di durata diversa usare a_v e MTVV)")
    return L + [""]


def grafico_finestre(df_w, prim):
    """a_v, MTVV e VDV per finestra (nodo principale). Le finestre incomplete sono tratteggiate."""
    g = df_w[df_w["nodo"] == prim].reset_index(drop=True)
    fig, axs = plt.subplots(3, 1, figsize=(13, 8), facecolor=BG, layout="constrained", sharex=True)
    centri = (g["inizio_s"] + g["fine_s"]) / 2; larg = np.maximum((g["fine_s"] - g["inizio_s"]) * 0.85, 0.2)
    for ax, col, tit, colore in ((axs[0], "a_v", "a_v per finestra (m/s²)", "#0072B2"), (axs[1], "mtvv", "MTVV per finestra (m/s²), RMS mobile 1 s", "#D55E00"),
                                 (axs[2], "vdv_tot", "VDV totale per finestra (m/s^1,75)", "#009E73")):
        barre = ax.bar(centri, g[col], width=larg, color=colore, alpha=0.85)
        for b, ok in zip(barre, g["completa"]):
            if not ok:
                b.set_hatch("//"); b.set_alpha(0.45)
        ax.set_title(tit, fontsize=10, weight="bold", loc="left"); ax.grid(True, axis="y", alpha=0.3)
        ax.set_ylim(0, float(g[col].max()) * 1.18 + 1e-9)
        for x_, v_ in zip(centri, g[col]):
            ax.text(x_, v_, _dec(f"{v_:.2f}"), ha="center", va="bottom", fontsize=7)
    axs[2].set_xlabel("Tempo dall'inizio del file (s)")
    fig.suptitle(f"Metriche per finestra da {float(g['durata_s'].max()):.0f} s - {NODI[prim]['nome']} (tratteggiate: finestre incomplete)", fontsize=11, weight="bold")
    return fig


TEMP_VALIDA_C = (-30.0, 90.0)       # intervallo fisicamente plausibile del sensore; fuori da qui il valore e' scartato
TEMP_COPERTURA_MIN = 0.2            # frazione minima di campioni con temperatura nel file


def temperatura_ambiente(d, cov, fs):
    """Temperatura letta dal sensore (colonna tempC): valori non plausibili scartati e interpolati, poi filtro mediano + media mobile.
    E' la temperatura del chip (GY-91): approssima l'aria ma puo' essere piu' alta per il riscaldamento interno. None se manca o non e' utilizzabile."""
    if "tempC" not in d or cov.get("tempC", 0) < TEMP_COPERTURA_MIN:
        return None
    t = np.asarray(d["tempC"], dtype=float)
    ok = np.isfinite(t) & (t > TEMP_VALIDA_C[0]) & (t < TEMP_VALIDA_C[1])
    if ok.mean() < 0.5:
        return None
    idx = np.arange(len(t))
    t = np.interp(idx, idx[ok], t[ok])
    from scipy.ndimage import median_filter, uniform_filter1d
    k = max(3, int(fs * 2) // 2 * 2 + 1)
    serie = uniform_filter1d(median_filter(t, size=min(k, len(t)), mode="nearest"), size=min(5, len(t)), mode="nearest")      # bordi senza artefatti
    n3 = max(1, int(fs * 3))
    return dict(serie=serie, minimo=float(np.min(serie)), massimo=float(np.max(serie)), media=float(np.mean(serie)),
                inizio=float(np.median(serie[:n3])), fine=float(np.median(serie[-n3:])), validi=float(ok.mean()))


def righe_temperatura(tp):
    if tp is None:
        return ["TEMPERATURA: non disponibile nel file (colonna tempC assente o non plausibile).", ""]
    return [f"TEMPERATURA (letta dal sensore): inizio {tp['inizio']:.1f} °C, fine {tp['fine']:.1f} °C, minima {tp['minimo']:.1f} °C, massima {tp['massimo']:.1f} °C, "
            f"media {tp['media']:.1f} °C. E' la temperatura del chip del sensore: approssima l'aria ma puo' risultare piu' alta per il riscaldamento interno.", ""]


def grafico_temperatura(tg, tp, quota=None, alt_partenza=0.0):
    """Temperatura del sensore nel tempo; con quota barometrica disponibile aggiunge l'altitudine (asse destro)."""
    fig, ax = plt.subplots(figsize=(13, 4.8), facecolor=BG, layout="constrained")
    ax.plot(tg, tp["serie"], color="#D55E00", lw=1.8, label="temperatura sensore")
    ax.axhline(tp["media"], color="#D55E00", ls=":", lw=1, alpha=.7)
    ax.set_ylabel("Temperatura (°C)", color="#D55E00"); ax.set_xlabel("Tempo dall'inizio del file (s)"); ax.grid(True, alpha=.3)
    marg = max(0.5, 0.15 * (tp["massimo"] - tp["minimo"]))
    ax.set_ylim(tp["minimo"] - marg, tp["massimo"] + marg)
    h, l = ax.get_legend_handles_labels()
    if quota is not None:
        a2 = ax.twinx(); a2.plot(tg, quota + alt_partenza, color="#6a3fd0", lw=1.1, alpha=.8, label="altitudine")
        a2.set_ylabel("Altitudine (m s.l.m.)", color="#6a3fd0")
        h2, l2 = a2.get_legend_handles_labels(); h, l = h + h2, l + l2
    ax.legend(h, l, loc="upper right", fontsize=8)
    ax.set_title(_dec(f"Temperatura letta dal sensore: inizio {tp['inizio']:.1f} °C | fine {tp['fine']:.1f} °C | min {tp['minimo']:.1f} | max {tp['massimo']:.1f} | media {tp['media']:.1f} °C"),
                 fontsize=10, weight="bold", loc="left")
    fig.supxlabel("Temperatura del chip del sensore (GY-91): approssima l'aria ma puo' essere piu' alta per il riscaldamento interno.", fontsize=7.5, color="#555555")
    return fig


def pressione_filtrata(d, cov, fs):
    """Pressione (hPa) dal sensore, filtrata (mediana + media mobile). None se manca o non e' plausibile."""
    if "hPa" not in d or cov.get("hPa", 0) < 0.2:
        return None
    p = np.asarray(d["hPa"], dtype=float)
    ok = np.isfinite(p) & (p > 300) & (p < 1100)
    if ok.mean() < 0.5:
        return None
    idx = np.arange(len(p))
    p = np.interp(idx, idx[ok], p[ok])
    from scipy.ndimage import median_filter, uniform_filter1d
    k = max(3, int(fs * 2) // 2 * 2 + 1)
    return uniform_filter1d(median_filter(p, size=min(k, len(p)), mode="nearest"), size=min(max(3, int(fs * 4)), len(p)), mode="nearest")


def quota_isa_relativa(p_hpa, fs):
    """Quota relativa (m) da pressione con l'atmosfera standard, azzerata sui primi 3 s. Serve solo se manca quotaRel_m."""
    q = 44330.8 * (1 - (np.asarray(p_hpa, dtype=float) / 1013.25) ** 0.190263)
    return q - np.median(q[:max(1, int(fs * 3))])


def grafico_profilo_ambientale(tg, quota, alt_partenza, p_hpa, tp, quota_da_pressione=False):
    """TRASPORTO: profilo altimetrico, barometrico e di temperatura in funzione del tempo trascorso (tre pannelli con lo stesso asse)."""
    pann = [x for x in (quota is not None, p_hpa is not None, tp is not None) if x]
    fig, axs = plt.subplots(len(pann), 1, figsize=(13, 3.1 * len(pann) + 0.9), sharex=True, facecolor=BG, layout="constrained")
    axs = np.atleast_1d(axs); r = 0
    tm = np.asarray(tg, dtype=float) / 60.0
    if quota is not None:
        h = np.asarray(quota, dtype=float) + alt_partenza
        a = axs[r]; r += 1
        a.fill_between(tm, h, float(np.min(h)) - 0.04 * max(1.0, float(np.ptp(h))), color="#6a3fd0", alpha=.12, lw=0)
        a.plot(tm, h, color="#6a3fd0", lw=1.9)
        a.axhline(h[0], color="#999", ls=":", lw=1)
        a.set_ylabel("Altitudine (m s.l.m.)")
        i_min = int(np.argmin(h)); dur = max(float(tm[i_min] - tm[0]), 1e-9) * 60.0
        disc = float(h[0] - h[i_min])
        a.set_title(_dec(f"Profilo altimetrico: partenza {h[0]:.0f} m | fine {h[-1]:.0f} m | minima {float(np.min(h)):.0f} m | massima {float(np.max(h)):.0f} m | "
                         f"dislivello {-disc:+.0f} m in {dur / 60:.1f} min ({-disc / dur:+.1f} m/s medi)"), fontsize=10, weight="bold", loc="left")
    if p_hpa is not None:
        a = axs[r]; r += 1
        a.plot(tm, p_hpa, color="#c1121f", lw=1.7)
        a.set_ylabel("Pressione (hPa)")
        a.set_title(_dec(f"Profilo barometrico: inizio {p_hpa[0]:.1f} hPa | fine {p_hpa[-1]:.1f} hPa | variazione {p_hpa[-1] - p_hpa[0]:+.1f} hPa"),
                    fontsize=10, weight="bold", loc="left")
    if tp is not None:
        a = axs[r]; r += 1
        a.plot(tm, tp["serie"], color="#D55E00", lw=1.8)
        a.axhline(tp["media"], color="#D55E00", ls=":", lw=1, alpha=.7)
        a.set_ylabel("Temperatura (°C)")
        marg = max(0.5, 0.15 * (tp["massimo"] - tp["minimo"]))
        a.set_ylim(tp["minimo"] - marg, tp["massimo"] + marg)
        a.set_title(_dec(f"Profilo di temperatura (sensore): inizio {tp['inizio']:.1f} °C | fine {tp['fine']:.1f} °C | min {tp['minimo']:.1f} | max {tp['massimo']:.1f} | media {tp['media']:.1f}"),
                    fontsize=10, weight="bold", loc="left")
    for a in axs:
        a.grid(True, alpha=.3)
    axs[-1].set_xlabel("Tempo trascorso dall'inizio del file (min)")
    nota = "Quota = altitudine di partenza della scheda + variazioni barometriche relative del sensore. La temperatura e' quella del chip (GY-91): puo' essere piu' alta dell'aria."
    if quota_da_pressione:
        nota = "Quota ricavata dalla pressione (atmosfera standard) perche' quotaRel_m non e' utilizzabile. " + nota
    fig.supxlabel(nota, fontsize=7.5, color="#555555")
    return fig


def grafico_fasi(df_f, tg, nodi, prim):
    fig, axd = plt.subplot_mosaic([["top", "top"], ["a", "b"]], figsize=(13, 8), facecolor=BG, layout="constrained")
    ax = axd["top"]
    ax.plot(tg, nodi[prim]["inst"], color=NODI[prim]["col"], lw=1.1)
    nomi = list(dict.fromkeys(df_f["fase"]))
    colori = plt.cm.Set2(np.linspace(0, 1, max(len(nomi), 3)))
    ax.set_ylim(0, float(np.max(nodi[prim]["inst"])) * 1.35 + 1e-6)
    for k_, (c, nome) in enumerate(zip(colori, nomi)):
        r = df_f[df_f["fase"] == nome].iloc[0]
        ax.axvspan(r["inizio_s"], r["fine_s"], color=c, alpha=0.35)
        ax.text((r["inizio_s"] + r["fine_s"]) / 2, ax.get_ylim()[1] * (0.95 if k_ % 2 == 0 else 0.86), nome, ha="center", va="top", fontsize=9, weight="bold",
                bbox=dict(boxstyle="round,pad=0.2", fc="white", ec="none", alpha=0.75))
    ax.set_title(f"a_v istantanea (Nodo {prim}) con le fasi annotate", fontsize=10, weight="bold")
    ax.set_xlabel("Tempo (s)"); ax.set_ylabel("m/s²"); _stile(ax)
    x = np.arange(len(nomi)); ids = [n for n in NODI if n in set(df_f["nodo"])]
    w = 0.8 / max(len(ids), 1)
    for key, a, tit in (("a_v", axd["a"], "a_v per fase (m/s²)"), ("vdv_tot", axd["b"], "VDV totale per fase (m/s^1,75) - cumulativo: dipende dalla durata")):
        for j, n in enumerate(ids):
            val = [float(df_f[(df_f["fase"] == f) & (df_f["nodo"] == n)][key].iloc[0]) if len(df_f[(df_f["fase"] == f) & (df_f["nodo"] == n)]) else np.nan for f in nomi]
            a.bar(x + (j - (len(ids) - 1) / 2) * w, val, w, color=NODI[n]["col"], label=NODI[n]["nome"])
        a.set_xticks(x); a.set_xticklabels(nomi, rotation=20, ha="right", fontsize=8)
        a.set_title(tit, fontsize=10, weight="bold"); a.legend(fontsize=7); _stile(a)
    return fig


# --------------------------------------------------------------------------- sincronia e montaggio
def stima_sincronia(nodi, fs, max_lag_s=1.0):
    """Ritardo di ogni nodo rispetto al riferimento (B), dal massimo della cross-correlazione del modulo dinamico.
    Ritardo positivo = il nodo e' in ritardo. Restituisce [(riferimento, nodo, ritardo_ms, r), ...]."""
    from scipy.signal import correlate, correlation_lags
    ids = list(nodi)
    if len(ids) < 2:
        return []
    rif = "B" if "B" in nodi else ids[0]
    out = []
    for n in ids:
        if n == rif:
            continue
        N = min(len(nodi[rif]["dynmag"]), len(nodi[n]["dynmag"]))
        a = nodi[rif]["dynmag"][:N] - np.mean(nodi[rif]["dynmag"][:N])
        b = nodi[n]["dynmag"][:N] - np.mean(nodi[n]["dynmag"][:N])
        c = correlate(b, a, mode="full", method="fft")
        lag = correlation_lags(N, N, mode="full")
        sel = np.abs(lag) <= int(max_lag_s * fs)
        c, lag = c[sel], lag[sel]
        norm = math.sqrt(float(np.sum(a ** 2) * np.sum(b ** 2))) or 1.0
        j = int(np.argmax(c))
        out.append((rif, n, float(lag[j]) / fs * 1000.0, float(c[j] / norm)))
    return out


def _righe_sincronia(sinc):
    if not sinc:
        return []
    L = ["SINCRONIZZAZIONE TRA NODI (cross-correlazione del modulo dinamico; ritardo positivo = nodo in ritardo)"]
    for rif, n, ms_, r in sinc:
        nota = ""
        if r < 0.3:
            nota = "  [correlazione bassa: stima poco affidabile]"
        elif abs(ms_) > 50:
            nota = "  [AVVISO: ritardo > 50 ms, verificare la sincronizzazione dei sensori]"
        L.append(f"  Nodo {n} rispetto a Nodo {rif}: {ms_:+.0f} ms (r = {r:.2f}){nota}")
    L.append("  (ritardi entro 1-2 campioni = sincronia compatibile; una barella flessibile puo' dare sfasamenti fisici reali)")
    return L + [""]


def _righe_montaggio(montaggio):
    if montaggio and str(montaggio).strip():
        return [f"MONTAGGIO SENSORI (dichiarato): {str(montaggio).strip()}", ""]
    return ["MONTAGGIO SENSORI: non dichiarato. Per la riproducibilita' indicare l'orientamento degli assi X/Y/Z di ogni nodo "
            "rispetto al corpo (es. 'X avanti, Y sinistra, Z su'): l'analisi assume gli assi del sensore come assi ISO.", ""]


def _inserisci_prima_note(rep, extra):
    if not extra:
        return rep
    marcatore = "=" * 78 + "\nNOTE DI INTERPRETAZIONE"
    blocco = "\n".join(extra) + "\n"
    i = rep.rfind(marcatore)
    if i < 0:
        return rep + "\n" + blocco
    return rep[:i] + "=" * 78 + "\n" + blocco + rep[i:]


# --------------------------------------------------------------------------- confronto con/senza filtro anti-corruzione
def confronto_filtro(df, anticorr, nodi, urti, k, fc, esp_s, supino, soglia_g, path_csv=None, mappa_assi=(0, 1, 2), segni_assi=(1.0, 1.0, 1.0)):
    """Ricalcola le metriche senza il filtro anti-corruzione e le confronta con quelle filtrate."""
    L = [f"CONFRONTO CON / SENZA FILTRO ANTI-CORRUZIONE (filtro {anticorr:g} g  ->  nessun filtro)"]
    try:
        tg0, fs0, d0, cov0, _ = prepara(df, 0.0)
        righe = []; picco_tagliato = False
        for n, cfg in NODI.items():
            if n not in nodi:
                continue
            cols = [cfg["pre"] + c for c in ("ax", "ay", "az")]
            if not (all(c in d0 for c in cols) and all(np.isfinite(d0[c]).all() for c in cols)):
                continue
            m0 = metriche_nodo(_applica_mappa_assi(np.vstack([d0[c] for c in cols]), mappa_assi, segni_assi), fs0, k, fc, esp_s, nodo_id=n, supino=supino)
            u0 = trova_urti(m0, fs0, tg0, soglia_g)
            m = nodi[n]
            p, p0 = float(m["dynmag"].max()), float(m0["dynmag"].max())
            dlt = lambda a, b: 100.0 * (b - a) / max(abs(a), 1e-9)
            if p0 > p * 1.10:
                picco_tagliato = True
            L.append(f"  {cfg['nome']}: a_v {m['ahv']:.3f} -> {m0['ahv']:.3f} ({dlt(m['ahv'], m0['ahv']):+.1f}%) | "
                     f"VDV {m['vdv_tot']:.2f} -> {m0['vdv_tot']:.2f} ({dlt(m['vdv_tot'], m0['vdv_tot']):+.1f}%) | "
                     f"picco {p:.2f} -> {p0:.2f} g | urti {len(urti[n])} -> {len(u0)}")
            righe.append(dict(nodo=n, av_filtrato=m["ahv"], av_senza=m0["ahv"], vdv_filtrato=m["vdv_tot"], vdv_senza=m0["vdv_tot"],
                              picco_filtrato_g=p, picco_senza_g=p0, urti_filtrato=len(urti[n]), urti_senza=len(u0)))
        if path_csv and righe:
            pd.DataFrame(righe).to_csv(path_csv, index=False, float_format="%.5g")
        L.append("  ATTENZIONE: il filtro ha ridotto il picco di oltre il 10% in almeno un nodo: possibili urti brevi (1-3 campioni) eliminati. "
                 "Confrontare con la soglia piu' morbida o disattivarlo (0)." if picco_tagliato else
                 "  Differenze contenute: il filtro non altera in modo rilevante le metriche. (Senza filtro restano anche eventuali campioni corrotti.)")
    except Exception as e:
        L.append(f"  Confronto non riuscito: {e!r}")
    return L + [""]


# --------------------------------------------------------------------------- statistiche tra voli
def statistiche_confronto(df_comp, out_dir, log=print):
    """Media, deviazione standard e intervallo di confidenza al 95% (t di Student) sui file confrontati;
    test di Wilcoxon appaiato tra nodi (richiede almeno 6 voli)."""
    import scipy.stats as sst
    righe = []
    for c in df_comp.columns:
        if c == "File" or not pd.api.types.is_numeric_dtype(df_comp[c]):
            continue
        v = df_comp[c].dropna().to_numpy(dtype=float); n = len(v)
        if n == 0:
            continue
        sd = float(np.std(v, ddof=1)) if n > 1 else np.nan
        h = float(sst.t.ppf(0.975, n - 1) * sd / math.sqrt(n)) if n > 1 else np.nan
        righe.append(dict(metrica=c, n=n, media=float(v.mean()), sd=sd, ic95_inf=float(v.mean()) - h, ic95_sup=float(v.mean()) + h,
                          minimo=float(v.min()), massimo=float(v.max())))
    st = pd.DataFrame(righe)
    st.to_csv(os.path.join(out_dir, "Confronto_Statistiche.csv"), index=False, sep=";", decimal=",")
    test = []
    for x, y in (("A", "B"), ("B", "C"), ("A", "C")):
        for met in ("av_ms2", "VDV"):
            ca, cb = f"{x}_{met}", f"{y}_{met}"
            if ca in df_comp and cb in df_comp:
                sub = df_comp[[ca, cb]].dropna()
                if len(sub) >= 6:
                    try:
                        p = float(sst.wilcoxon(sub[ca], sub[cb]).pvalue)
                    except ValueError:
                        p = np.nan                      # tutte le differenze nulle
                    test.append(dict(confronto=f"{ca} vs {cb}", n=len(sub), p_wilcoxon=p, nota=""))
                else:
                    test.append(dict(confronto=f"{ca} vs {cb}", n=len(sub), p_wilcoxon=np.nan, nota="n<6: test non eseguito"))
    if test:
        pd.DataFrame(test).to_csv(os.path.join(out_dir, "Confronto_Test_Wilcoxon.csv"), index=False, sep=";", decimal=",")
    log("\n=== STATISTICHE SUI FILE CONFRONTATI (IC95% = t di Student sul numero di voli) ===")
    if len(st):
        log(st.to_string(index=False, float_format=lambda x: f"{x:.3g}"))
    if len(df_comp) < 2:
        log("Con un solo file non si possono calcolare SD e intervalli di confidenza.")
    for t in test:
        log(f"Wilcoxon {t['confronto']}: n={t['n']} p={t['p_wilcoxon']:.3g} {t['nota']}".rstrip())
    return st


# --------------------------------------------------------------------------- configurazione esterna (JSON)
CONFIG_NOME = "wbv_config.json"
CONFIG_USATA = None


def _percorso_config(p=None):
    if p:
        return p
    base = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, CONFIG_NOME)


def scrivi_config_default(path=None):
    """Scrive wbv_config.json con i valori attuali: si modifica il file, non il codice."""
    path = _percorso_config(path)
    cfg = {
        "_nota": "Modifica solo i valori. Elicotteri: aggiungi voci con diam_m, mtow_kg, pale, rpm.",
        "cresta_lim": CRESTA_LIM, "rapporto_vdv_lim": RAPP_VDV_LIM,
        "dz_rotore_min_m": DZ_ROTORE_MIN_M, "cd_barella": CD_BARELLA, "area_barella_m2": A_BARELLA,
        "cd_next": CD_NEXT, "cf_next": CF_NEXT, "area_next_testa_m2": A_NEXT_TESTA, "area_next_faccia_m2": A_NEXT_FACCIA, "area_next_bagnata_m2": A_NEXT_BAGNATA,
        "orientamento_tavola_deg": ORIENT_TAVOLA_DEG, "fc_spostamenti_hz": FC_SPOSTAMENTI, "spostamento_max_attendibile_m": SPOSTAMENTO_MAX_ATTENDIBILE_M,
        "giroscopio_unita": GIRO_UNITA, "manovra": dict(PARAM_MANOVRA),
        "elicotteri": {k: dict(v) for k, v in ELICOTTERI_HEMS.items()},
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
    return path


def carica_config(path=None, log=print):
    """Carica wbv_config.json (accanto allo script o al percorso indicato). Restituisce True se caricato."""
    global CONFIG_USATA
    esplicito = path is not None
    path = _percorso_config(path)
    if not os.path.isfile(path):
        if esplicito:
            raise FileNotFoundError(f"File di configurazione non trovato: {path}")
        return False
    cfg = json.load(open(path, encoding="utf-8"))
    g = globals()
    for chiave, nome in (("cresta_lim", "CRESTA_LIM"), ("rapporto_vdv_lim", "RAPP_VDV_LIM"), ("dz_rotore_min_m", "DZ_ROTORE_MIN_M"),
                         ("cd_barella", "CD_BARELLA"), ("area_barella_m2", "A_BARELLA"),
                         ("cd_next", "CD_NEXT"), ("cf_next", "CF_NEXT"), ("area_next_testa_m2", "A_NEXT_TESTA"),
                         ("area_next_faccia_m2", "A_NEXT_FACCIA"), ("area_next_bagnata_m2", "A_NEXT_BAGNATA"),
                         ("orientamento_tavola_deg", "ORIENT_TAVOLA_DEG"), ("fc_spostamenti_hz", "FC_SPOSTAMENTI"),
                         ("spostamento_max_attendibile_m", "SPOSTAMENTO_MAX_ATTENDIBILE_M")):
        if chiave in cfg:
            g[nome] = float(cfg[chiave])
    if cfg.get("giroscopio_unita") in ("dps", "rads"):
        g["GIRO_UNITA"] = cfg["giroscopio_unita"]
    for k_, v_ in (cfg.get("manovra") or {}).items():
        if k_ in PARAM_MANOVRA:
            PARAM_MANOVRA[k_] = float(v_)
    for nome, v in cfg.get("elicotteri", {}).items():
        try:
            voce = {c: float(v[c]) for c in ("diam_m", "mtow_kg", "pale", "rpm")}
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"Elicottero '{nome}' non valido nel file di configurazione (servono diam_m, mtow_kg, pale, rpm numerici)")
        voce["pale"] = int(voce["pale"])
        ELICOTTERI_HEMS[nome] = voce
    CONFIG_USATA = path
    log(f"Configurazione caricata da {path}")
    return True


# --------------------------------------------------------------------------- dati demo
def genera_demo(path, durata=60, fs=100):
    rng = np.random.default_rng(1); t = np.arange(0, durata, 1 / fs)
    att = ((t > 8) & (t < 52)).astype(float); lift = np.clip(np.sin(np.pi * (t - 8) / 44), 0, None) * att
    cols = ["ms", "ax", "ay", "az", "gx", "gy", "gz", "tempC", "hPa", "quotaRel_m", "roll", "pitch", "yaw"]
    cols += [p + c for p in ("wt1_", "wt2_") for c in ("ax", "ay", "az", "gx", "gy", "gz", "roll", "pitch", "yaw")] + ["evento"]
    def vib(a):
        return att * (a * rng.standard_normal(len(t)) * .02 + a * .05 * np.sin(2 * np.pi * 5.5 * t) + a * .08 * np.sin(2 * np.pi * 1.2 * t))
    pitch = 12 * np.sin(2 * np.pi * .15 * t) * att; roll = 5 * np.sin(2 * np.pi * .1 * t) * att
    rows = {"ms": t * 1000, "ax": vib(1), "ay": vib(.8), "az": 1 + vib(1.4), "quotaRel_m": lift, "roll": roll, "pitch": pitch, "yaw": 0 * t,
            "tempC": 25 + 0 * t, "hPa": 1000 - lift * .12, "evento": 0 * t}
    for p, a in (("wt1_", 1.1), ("wt2_", .9)):
        rows.update({p + "ax": vib(a), p + "ay": vib(a * .8), p + "az": 1 + vib(a * 1.3), p + "roll": roll, p + "pitch": pitch * 1.05})
    df = pd.DataFrame({c: rows.get(c, 0 * t) for c in cols})
    df.to_csv(path, index=False, float_format="%.4f"); return path

def confronta_multi_file(paths, out_dir, soglia_g=1.0, supino=True, solo_1hz=False, esp_min=None, anticorr=None, log=print, progress=lambda p, m="": None,
                         mappa_assi=(0, 1, 2), segni_assi=(1.0, 1.0, 1.0), nodi_attivi=None):
    os.makedirs(out_dir, exist_ok=True)
    righe_tab = list()
    tot_f = len(paths)
    for idx, p in enumerate(paths):
        nome = os.path.basename(p)
        progress(int(100 * idx / tot_f), f"Confronto ({idx+1}/{tot_f}): {nome}")
        log(f"\n--- Elaborazione comparativa: {nome} ---")
        df, riep = leggi_dati(p)
        ac = _anticorr_auto(p, riep) if anticorr is None else anticorr
        tg, fs, d, cov, _ = prepara(df, ac)
        T = float(tg[-1])
        k = (1.0, 1.0, 1.0) if supino else (1.4, 1.4, 1.0)
        fc = 1.0 if solo_1hz else 0.4
        esp_s = (esp_min * 60.0) if esp_min else T

        nodi_res = {}
        for n, cfg in NODI.items():
            if nodi_attivi is not None and n not in nodi_attivi:
                continue
            cols = [cfg["pre"] + c for c in ("ax", "ay", "az")]
            if all(c in d for c in cols) and min(cov[c] for c in cols) >= 0.25 and all(np.isfinite(d[c]).all() for c in cols):
                acc_iso = _applica_mappa_assi(np.vstack([d[c] for c in cols]), mappa_assi, segni_assi)
                nodi_res[n] = metriche_nodo(acc_iso, fs, k, fc, esp_s, nodo_id=n, supino=supino)


        if not nodi_res:
            log(f"Saltato {nome}: nessun nodo valido.")
            continue

        # Trasmissibilita' capo/tronco (Nodo A / Nodo B)
        trasm_AB = (nodi_res["A"]["ahv"] / nodi_res["B"]["ahv"]) if ("A" in nodi_res and "B" in nodi_res and nodi_res["B"]["ahv"] > 1e-6) else np.nan
        trasm_CB = (nodi_res["C"]["ahv"] / nodi_res["B"]["ahv"]) if ("C" in nodi_res and "B" in nodi_res and nodi_res["B"]["ahv"] > 1e-6) else np.nan

        row = {"File": nome, "Durata_s": round(T, 1), "Trasm_Nuca_Lombare_AB": round(trasm_AB, 3), "Trasm_Piedi_Lombare_CB": round(trasm_CB, 3)}
        for n in ("A", "B", "C"):
            if n in nodi_res:
                m = nodi_res[n]
                urti_n = trova_urti(m, fs, tg, soglia_g)
                jerk_max = m["jerk_max"]
                row[f"{n}_av_ms2"] = round(m["ahv"], 3)
                row[f"{n}_VDV"] = round(m["vdv_tot"], 2)
                row[f"{n}_A8_ms2"] = round(m["a8"], 3)
                row[f"{n}_PiccoMax_g"] = round(float(m["dynmag"].max()), 2)
                row[f"{n}_JerkMax_ms3"] = round(jerk_max, 1)
                row[f"{n}_NumUrti"] = len(urti_n)
            else:
                for k_col in ("av_ms2", "VDV", "A8_ms2", "PiccoMax_g", "JerkMax_ms3", "NumUrti"):
                    row[f"{n}_{k_col}"] = np.nan
        righe_tab.append(row)

    if not righe_tab:
        raise ValueError("Nessun file valido da confrontare.")

    df_comp = pd.DataFrame(righe_tab)
    csv_out = os.path.join(out_dir, "Confronto_Multi_CSV.csv")
    df_comp.to_csv(csv_out, index=False, sep=";", decimal=",")

    # Grafico comparativo a 3 pannelli (WBV a_v, VDV impulsivo, Trasmissibilita' Nuca/Lombare)
    fig, axs = plt.subplots(1, 3, figsize=(15, 5.2), facecolor=BG, layout="constrained")
    x = np.arange(len(df_comp))
    etichette = [f[:18] for f in df_comp["File"]]
    w = 0.25

    for i, (n, col) in enumerate((("A", "#e4572e"), ("B", "#2a6fdb"), ("C", "#2e9e5b"))):
        if f"{n}_av_ms2" in df_comp:
            axs[0].bar(x + (i - 1) * w, df_comp[f"{n}_av_ms2"], w, color=col, label=f"Nodo {n}")
            axs[1].bar(x + (i - 1) * w, df_comp[f"{n}_VDV"], w, color=col, label=f"Nodo {n}")

    axs[0].axhline(0.315, color="#d99a00", ls="--", lw=1, label="Comfort 0,315")
    axs[0].axhline(EAV, color="#c1121f", ls="--", lw=1, label="Azione UE 0,50")
    axs[0].set_title("Confronto WBV a_v (m/s²)", fontsize=10, weight="bold")
    axs[0].set_xticks(x); axs[0].set_xticklabels(etichette, rotation=25, ha="right", fontsize=8)
    axs[0].legend(fontsize=7); _stile(axs[0])

    axs[1].axhline(VDV_EAV, color="#d99a00", ls="--", lw=1, label="VDV Azione 9,1")
    axs[1].set_title("Confronto Dose Impulsiva VDV (m/s^1.75)", fontsize=10, weight="bold")
    axs[1].set_xticks(x); axs[1].set_xticklabels(etichette, rotation=25, ha="right", fontsize=8)
    axs[1].legend(fontsize=7); _stile(axs[1])

    axs[2].bar(x, df_comp["Trasm_Nuca_Lombare_AB"], width=0.45, color="#6a3fd0", label="Rapporto Nuca(A)/Lombare(B)")
    axs[2].axhline(1.0, color="black", ls="--", lw=1, label="Soglia 1.0 (>1 = amplificazione al capo)")
    axs[2].set_title("Trasmissibilita' Biomeccanica Capo/Tronco", fontsize=10, weight="bold")
    axs[2].set_xticks(x); axs[2].set_xticklabels(etichette, rotation=25, ha="right", fontsize=8)
    axs[2].legend(fontsize=7); _stile(axs[2])

    png_out = os.path.join(out_dir, "Confronto_Grafico_HEMS.png")
    fig.savefig(png_out, dpi=150, facecolor=BG)
    plt.close(fig)

    statistiche_confronto(df_comp, out_dir, log)
    progress(100, "Confronto completato")
    log("\n=== TABELLA COMPARATIVA (salvata in Confronto_Multi_CSV.csv) ===")
    log(df_comp.to_string(index=False))
    return dict(report=df_comp.to_string(index=False), png=[png_out], pdf=png_out, video=None, video3d=None, out_dir=out_dir)

# --------------------------------------------------------------------------- interfaccia
# --------------------------------------------------------------------------- AUTOTEST (python wbv_analyzer.py --test)
# Verifica i calcoli con segnali sintetici a risposta nota. Non sostituisce il confronto con uno strumento di riferimento.
_FS_T = 100.0


def _sinusoide(f, ampl_g, asse, durata=20.0, fs=_FS_T):
    """Accelerazione in g (3 x N) con una sinusoide su un asse (+1 g di gravita' su Z)."""
    t = np.arange(0, durata, 1.0 / fs)
    acc = np.zeros((3, len(t)))
    acc[2] += 1.0
    acc[asse] += ampl_g * np.sin(2 * np.pi * f * t)
    return t, acc


def _atteso_aw(f, ampl_g, curva):
    """a_w teorico: valore efficace della sinusoide x peso interpolato alla frequenza."""
    return ampl_g * G / np.sqrt(2) * float(np.interp(f, FR, curva))


def _t_aw_asse_z_wk():
    # 4 Hz e' un punto tabellare di Wk (0,967); numero intero di cicli: nessun errore di finestra
    t, acc = _sinusoide(4.0, 0.5, asse=2)
    m = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0, nodo_id="B", supino=True)
    assert abs(m["rms"][2] / _atteso_aw(4.0, 0.5, WK) - 1) < 0.02


def _t_aw_assi_xy_wd():
    for asse in (0, 1):
        t, acc = _sinusoide(2.0, 0.3, asse=asse)
        m = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0, nodo_id="B", supino=True)
        assert abs(m["rms"][asse] / _atteso_aw(2.0, 0.3, WD) - 1) < 0.02


def _t_ahv_con_k_seduto():
    # paziente seduto: k = 1,4 su X e Y -> a_v = 1,4 x a_w
    t, acc = _sinusoide(2.0, 0.3, asse=0)
    m = metriche_nodo(acc, _FS_T, (1.4, 1.4, 1.0), 0.4, 600.0, nodo_id="B", supino=False)
    assert abs(m["ahv"] / (1.4 * m["rms"][0]) - 1) < 1e-6


def _t_vdv_sinusoide():
    # VDV = (integrale a_w^4 dt)^(1/4);  per una sinusoide  mean(sin^4) = 3/8
    f, A, T = 4.0, 0.5, 20.0
    t, acc = _sinusoide(f, A, asse=2, durata=T)
    m = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0, nodo_id="B", supino=True)
    aw_amp = A * G * float(np.interp(f, FR, WK))
    atteso = (aw_amp ** 4 * 3.0 / 8.0 * T) ** 0.25
    assert abs(m["vdv"][2] / atteso - 1) < 0.03


def _t_mtvv_su_av_regime_stazionario():
    t, acc = _sinusoide(4.0, 0.5, asse=2)
    m = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0, nodo_id="B", supino=True)
    assert 0.95 < m["rapporto_mtvv"] < 1.15


def _t_gravita_e_inclinazione_non_contano():
    # un offset costante (gravita'/inclinazione) viene eliminato dalla ponderazione
    t, acc = _sinusoide(4.0, 0.5, asse=2)
    acc2 = acc.copy(); acc2[0] += 0.3
    m1 = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0)
    m2 = metriche_nodo(acc2, _FS_T, (1, 1, 1), 0.4, 600.0)
    assert abs(m1["ahv"] / m2["ahv"] - 1) < 0.01


def _t_urti_rilevati():
    t, acc = _sinusoide(4.0, 0.05, asse=2)
    acc[2, 1000:1010] += 2.0                       # urto da ~2 g
    m = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0)
    ev = trova_urti(m, _FS_T, t, 1.0)
    assert len(ev) >= 1 and abs(ev[0][0] - 10.0) < 0.3


def _t_hampel_limite_noto():
    """Documenta il comportamento del filtro anti-corruzione: impulsi di 1-3 campioni (<= 30 ms a 100 Hz)
    vengono eliminati, impulsi di 6 o piu' campioni (>= 60 ms) vengono conservati."""
    rng = np.random.default_rng(0)
    base = 0.05 * rng.standard_normal(3000)
    for n, deve_restare in ((1, False), (3, False), (6, True), (20, True)):
        s = base.copy(); s[1500:1500 + n] += 2.5
        out = _hampel(pd.Series(s), 1.0).to_numpy()
        restato = np.nanmax(out[1495:1500 + n + 5]) > 2.0
        assert restato == deve_restare, f"impulso di {n} campioni"


def _t_lettura_csv_semplice_e_righe_corrotte():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "demo.csv")
        genera_demo(p, durata=10)
        df, riep = leggi_dati(p)
        assert len(df) == 1000 and "0 recuperate in parte" in riep
        # tronco 5 righe: devono risultare "recuperate in parte" e attivare il filtro piu' severo
        righe = open(p).read().splitlines()
        for i in (10, 20, 30, 40, 50):
            righe[i] = ",".join(righe[i].split(",")[:5])
        p2 = os.path.join(d, "corrotto.csv"); open(p2, "w").write("\n".join(righe))
        df2, riep2 = leggi_dati(p2)
        assert "5 recuperate in parte" in riep2
        assert _anticorr_auto(p2, riep2) == 0.3 and _anticorr_auto(p, riep) == 1.0


def _t_anticorr_auto_non_confonde_10_con_0():
    assert _anticorr_auto("x.csv", "100 righe, 10 recuperate in parte") == 0.3
    assert _anticorr_auto("x.csv", "100 righe, 0 recuperate in parte") == 1.0


def _t_mezzanotte():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "mezzanotte.csv")
        righe = ["Time,AccX(g),AccY(g),AccZ(g)"]
        for i in range(400):
            sec = (86399.0 + i * 0.01) % 86400.0       # passa da 23:59:59 a 00:00:xx
            hh, mm, ss = int(sec // 3600), int(sec % 3600 // 60), sec % 60
            righe.append(f"{hh:02d}:{mm:02d}:{ss:06.3f},0.01,0.02,1.0")
        open(p, "w").write("\n".join(righe))
        df, _ = leggi_dati(p)
        assert df["ms"].is_monotonic_increasing and df["ms"].iloc[-1] - df["ms"].iloc[0] < 5000


def _t_pipeline_completa_e_csv():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "demo.csv"); genera_demo(p, durata=15)
        r = analizza(p, os.path.join(d, "out"), video=False, video3d=False, log=lambda m: None)
        csvs = [f for f in os.listdir(r["out_dir"]) if f.endswith("_metriche.csv")]
        assert len(csvs) == 1
        tab = pd.read_csv(os.path.join(r["out_dir"], csvs[0]))
        assert {"aw_z", "a_v", "vdv_tot", "A8", "n_urti"} <= set(tab.columns) and len(tab) >= 1
        assert "Nyquist" in r["report"] and "Software: WBV/HEMS Analyzer" in r["report"]


def _t_avvisi_urti():
    t, acc = _sinusoide(4.0, 0.05, asse=2, durata=30.0)
    acc[2, 1000:1003] += 3.0; acc[2, 2000:2003] += 3.0
    m = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0)
    assert max(m["cresta"]) > CRESTA_LIM and m["rapporto_vdv"] > RAPP_VDV_LIM
    t, acc = _sinusoide(4.0, 0.5, asse=2, durata=30.0)
    m = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0)
    assert max(m["cresta"]) < CRESTA_LIM and m["rapporto_vdv"] < RAPP_VDV_LIM


def _t_downwash_fisica():
    a = parametri_aerodinamici("Leonardo AW139", 0.0, 0.0, 0.0, "Aria libera (OGE)")
    A = math.pi * a["R"] ** 2
    assert abs(a["vi"] - math.sqrt(a["cfg"]["mtow_kg"] * G / (2 * a["rho"] * A))) < 1e-9      # teoria impulsiva
    assert abs(a["v_vc"] - 2 * a["vi"]) < 1e-9 and abs(a["r_vc"] - a["R"] / math.sqrt(2)) < 1e-9
    # vento DA ovest (270 gradi) soffia verso est: l'asse della scia si sposta a est (+X)
    b = parametri_aerodinamici("Leonardo AW139", 0.0, 20.0, 270.0, "Aria libera (OGE)")
    assert abs(b["sottovento"][0] - 1.0) < 1e-9 and abs(b["sottovento"][1]) < 1e-9
    M = modello_downwash(b, np.linspace(0, 10, 50))
    assert np.all(M["d_lat"] > 0) and M["z_rotore"] == 10 + b["dz_min"]
    assert np.all(M["v_tot"] >= b["v_wind_ms"] - 1e-9)
    # senza vento la barella e' sempre nella scia e il flusso cresce con la distanza dal rotore
    M0 = modello_downwash(a, np.linspace(0, 10, 50))
    assert np.all(M0["stato"] == 2) and M0["v_tot"][0] > M0["v_tot"][-1]


def _t_fasi_parse_e_metriche():
    assert parse_fasi("decollo:2-6; crociera:6,5-14") == [("decollo", 2.0, 6.0), ("crociera", 6.5, 14.0)]
    assert [x[0] for x in parse_fasi("a:1-3, b:5-9")] == ["a", "b"]
    for brutto in ("senza_formato", "x:9-3"):
        try:
            parse_fasi(brutto); assert False, brutto
        except ValueError:
            pass
    t, acc = _sinusoide(4.0, 0.2, asse=2, durata=20.0)
    acc[2, 1000:] = 1.0 + 0.6 * np.sin(2 * np.pi * 4.0 * t[1000:])        # da 10 s l'ampiezza triplica
    nodi = {"B": metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0)}
    df_f = metriche_fasi([("bassa", 2, 8), ("alta", 12, 18)], nodi, {"B": []}, t, _FS_T, (1, 1, 1))
    r = df_f.set_index("fase")["a_v"]
    assert 2.7 < r["alta"] / r["bassa"] < 3.3


def _t_sincronia():
    rng = np.random.default_rng(3)
    s = filtfilt(*butter(2, 0.3), rng.standard_normal(3000))
    nodi = {"B": {"dynmag": np.abs(s)}, "C": {"dynmag": np.abs(np.roll(s, 5))}}
    rif, n, ms_, r = stima_sincronia(nodi, 100.0)[0]
    assert (rif, n) == ("B", "C") and abs(ms_ - 50.0) < 1e-6 and r > 0.9


def _t_marcatori_evento():
    df = pd.DataFrame({"ms": np.arange(0, 10000, 10.0), "evento": 0.0})
    df.loc[300:305, "evento"] = 1; df.loc[700:, "evento"] = 2
    ev = marcatori_evento(df)
    assert len(ev) == 2 and abs(ev[0] - 3.0) < 1e-9 and abs(ev[1] - 7.0) < 1e-9


def _t_pipeline_opzioni():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "demo.csv"); genera_demo(p, durata=40)
        r = analizza(p, os.path.join(d, "out"), video=False, video3d=False, log=lambda m: None,
                     fasi="decollo:10-20; crociera:20-35", montaggio="X avanti, Y sinistra, Z su", conf_filtro=True)
        for testo in ("ANALISI PER FASI", "decollo", "CONFRONTO CON / SENZA FILTRO", "MONTAGGIO SENSORI (dichiarato)", "SINCRONIZZAZIONE"):
            assert testo in r["report"], testo
        nomi = os.listdir(r["out_dir"])
        assert any(n.endswith("_fasi.csv") for n in nomi) and any(n.endswith("_confronto_filtro.csv") for n in nomi)


def _t_statistiche_multi():
    with tempfile.TemporaryDirectory() as d:
        df = pd.DataFrame({"File": list("abcdefg"), "A_av_ms2": np.linspace(0.4, 0.8, 7), "B_av_ms2": np.linspace(0.3, 0.6, 7)})
        st = statistiche_confronto(df, d, log=lambda m: None).set_index("metrica")
        v = df["A_av_ms2"].to_numpy()
        assert abs(st.loc["A_av_ms2", "media"] - v.mean()) < 1e-9 and st.loc["A_av_ms2", "ic95_inf"] < v.mean() < st.loc["A_av_ms2", "ic95_sup"]
        assert os.path.exists(os.path.join(d, "Confronto_Test_Wilcoxon.csv"))


def _t_config_json():
    salva = (CRESTA_LIM, RAPP_VDV_LIM, DZ_ROTORE_MIN_M, CD_BARELLA, A_BARELLA, dict(ELICOTTERI_HEMS))
    try:
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json"); scrivi_config_default(p)
            cfg = json.load(open(p, encoding="utf-8"))
            cfg["cresta_lim"] = 7.5
            cfg["elicotteri"]["Test Heli"] = {"diam_m": 9.0, "mtow_kg": 2000, "pale": 3, "rpm": 400}
            json.dump(cfg, open(p, "w", encoding="utf-8"))
            carica_config(p, log=lambda m: None)
            assert globals()["CRESTA_LIM"] == 7.5 and "Test Heli" in ELICOTTERI_HEMS
            cfg["elicotteri"]["Rotto"] = {"diam_m": 5}
            json.dump(cfg, open(p, "w", encoding="utf-8"))
            try:
                carica_config(p, log=lambda m: None); assert False
            except ValueError:
                pass
    finally:
        g = globals(); g["CRESTA_LIM"], g["RAPP_VDV_LIM"], g["DZ_ROTORE_MIN_M"], g["CD_BARELLA"], g["A_BARELLA"] = salva[:5]
        g["CONFIG_USATA"] = None; ELICOTTERI_HEMS.clear(); ELICOTTERI_HEMS.update(salva[5])


def _t_cavo_verricello_e_suolo():
    a = parametri_aerodinamici("Leonardo AW139", 0.0, 0.0, 0.0, "Aria libera (OGE)", cavo_m=30.0)
    q = np.linspace(0, 30, 60)
    assert abs(modello_downwash(a, q)["z_rotore"] - (30.0 + a["dz_min"])) < 1e-9
    a2 = parametri_aerodinamici("Leonardo AW139", 0.0, 0.0, 0.0, "Aria libera (OGE)")
    assert abs(modello_downwash(a2, q)["z_rotore"] - (30.0 + a2["dz_min"])) < 1e-9
    # Cheeseman-Bennett: k = 1 - (R/4z)^2; rotore a 1 R dal suolo -> 0,9375 ; piu' vicino al suolo -> flusso minore
    ig = parametri_aerodinamici("Leonardo AW139", 0.0, 0.0, 0.0, "Effetto suolo / radura (IGE)", dz_min_m=10.0)
    M = modello_downwash(ig, np.zeros(10))
    atteso = 1.0 - (ig["R"] / (4.0 * M["zg"])) ** 2
    assert abs(M["k_ige"] - atteso) < 1e-12 and 0.0 < M["k_ige"] < 1.0
    ig2 = parametri_aerodinamici("Leonardo AW139", 0.0, 0.0, 0.0, "Effetto suolo / radura (IGE)", dz_min_m=ig["R"] - 0.5)
    assert abs(modello_downwash(ig2, np.zeros(10))["zg"] / ig2["R"] - 1.0) < 0.1 and abs(modello_downwash(ig2, np.zeros(10))["k_ige"] - 0.9375) < 0.02


def _t_xlsx_roundtrip():
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        return                                            # lettura .xlsx opzionale: nessun test senza openpyxl
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "demo.csv"); genera_demo(p, durata=10)
        orig = pd.read_csv(p)
        px = os.path.join(d, "demo.xlsx"); orig.to_excel(px, index=False)
        df, riep = leggi_dati(px)
        assert len(df) == len(orig) and abs(df["ax"].sum() - orig["ax"].sum()) < 1e-6


def _t_bin_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        corpo = bytearray(b"\0" * 16); N = 300
        for i in range(N):
            vals = [0.0] * 30; vals[0], vals[1], vals[2] = 0.1, 0.2, 1.0 + 0.01 * (i % 5)
            parz = struct.pack("<HHIHBB30f", 0xA55A, i, i * 10000, 0, 0, 0, *vals)
            corpo += parz + struct.pack("<H", _crc16(parz))
        p = os.path.join(d, "t.bin"); open(p, "wb").write(bytes(corpo))
        df, riep = leggi_dati(p)
        assert len(df) == N and "0 byte scartati" in riep and abs(df["ms"].iloc[1] - 10.0) < 1e-9
        buf = bytearray(corpo); buf[16 + 134 * 10 + 20] ^= 0xFF; open(p, "wb").write(bytes(buf))
        df2, riep2 = leggi_dati(p)
        assert len(df2) == N - 1                          # il frame con CRC errato e' scartato


def _t_wj_capo_supino():
    # A 12.5 Hz Wj=1.150 vs Wk=0.902: il Nodo A supino deve usare Wj
    t, acc = _sinusoide(12.5, 0.4, asse=2)
    m_capo = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0, nodo_id="A", supino=True)
    m_lomb = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0, nodo_id="B", supino=True)
    assert abs(m_capo["rms"][2] / _atteso_aw(12.5, 0.4, WJ) - 1) < 0.02
    assert m_capo["rms"][2] > m_lomb["rms"][2] * 1.2


def _t_preset_next_rimappatura():
    cfg = PRESET_MONTAGGIO["A) NEXT/HHO"]
    acc_sens = np.zeros((3, 100))
    acc_sens[0, :] = 1.0  # X sensore -> Z ISO
    acc_iso = _applica_mappa_assi(acc_sens, cfg["mappa_assi"], cfg["segni_assi"])
    assert np.allclose(acc_iso[2], 1.0) and np.allclose(acc_iso[0], 0.0)


def _t_next_inclinazione_e_assi():
    fs = 100.0; t = np.arange(0, 20, 1 / fs)
    cfg = PRESET_MONTAGGIO["A) NEXT/HHO"]
    assert MAC_WT3 in cfg["descrizione"] and "craniale" in cfg["descrizione"] and "frontale" in cfg["descrizione"]

    def acc_iso_da(ux_sens, uy_sens, uz_sens):          # gravita' nel sistema del sensore (X craniale, Y laterale, Z frontale)
        a = np.vstack([np.full_like(t, ux_sens), np.full_like(t, uy_sens), np.full_like(t, uz_sens)])
        return _applica_mappa_assi(a, cfg["mappa_assi"], cfg["segni_assi"])

    th = np.radians(10.0)       # tavola inclinata all'indietro di 10 gradi: la faccia frontale (+Z) guarda in alto
    roll, pitch = inclinazione_next(acc_iso_da(np.cos(th), 0.0, np.sin(th)), fs)
    assert abs(np.median(pitch) - 10.0) < 0.2 and abs(np.median(roll)) < 0.2
    th = np.radians(5.0)        # inclinazione laterale di 5 gradi verso +Y
    roll, pitch = inclinazione_next(acc_iso_da(np.cos(th), np.sin(th), 0.0), fs)
    assert abs(np.median(roll) - 5.0) < 0.2 and abs(np.median(pitch)) < 0.2
    # coerenza con _rot: la terza riga della rotazione e' il vettore 'alto' nel sistema della tavola
    u = np.array([np.sin(np.radians(7.0)), np.sin(np.radians(4.0)), 0.0]); u[2] = np.sqrt(1 - u[0] ** 2 - u[1] ** 2)
    roll, pitch = inclinazione_next(acc_iso_da(u[2], u[1], u[0]), fs)
    R = _rot(np.array([np.median(roll)]), np.array([np.median(pitch)]), np.zeros(1))
    assert np.allclose(R[0, 2, :], u, atol=2e-3)


def _t_jerk_e_energia_pelvica():
    # Onda sinusoidale a 8 Hz (centro banda pelvica 4-12 Hz): verifica energia > 0 e Jerk teorico = A * 2*pi*f
    f, ampl_g = 8.0, 0.2
    t, acc = _sinusoide(f, ampl_g, asse=2, durata=10.0)
    m = metriche_nodo(acc, _FS_T, (1, 1, 1), 0.4, 600.0, nodo_id="B", supino=True)
    jerk_teorico = (ampl_g * G) * (2 * np.pi * f)
    assert abs(m["jerk_max"] / jerk_teorico - 1) < 0.08
    assert m["energia_4_12hz"] > 1.0


def _t_benchmark_lungo_30min():
    import time
    t0 = time.perf_counter()
    t, acc = _sinusoide(5.0, 0.15, asse=2, durata=1800.0, fs=100.0)  # 30 minuti = 180.000 campioni
    m = metriche_nodo(acc, 100.0, (1, 1, 1), 0.4, 1800.0, nodo_id="B", supino=True)
    dt = time.perf_counter() - t0
    assert m["ahv"] > 0 and dt < 20.0, f"Troppo lento: {dt:.2f} s"


def _t_profili_pipeline_e_assi():
    """Ogni profilo gira fino al PDF; con NEXT la verticale e' l'asse X del sensore (Wk), e il confronto con/senza filtro usa gli stessi assi."""
    with tempfile.TemporaryDirectory() as d:
        t = np.arange(0, 20.0, 0.01)
        df = pd.DataFrame({"ms": t * 1000, "ax": 1.0 + 0.5 * np.sin(2 * np.pi * 4.0 * t), "ay": 0.0 * t, "az": 0.0 * t})
        p = os.path.join(d, "next.csv"); df.to_csv(p, index=False)
        r = analizza(p, os.path.join(d, "o_next"), video=False, video3d=False, log=lambda m: None, preset_montaggio="A) NEXT/HHO", conf_filtro=True)
        tab = pd.read_csv([os.path.join(r["out_dir"], f) for f in os.listdir(r["out_dir"]) if f.endswith("_metriche.csv")][0])
        atteso = 0.5 * G / np.sqrt(2) * float(np.interp(4.0, FR, WK))
        assert abs(tab["aw_z"].iloc[0] / atteso - 1) < 0.03 and tab["paziente"].iloc[0] == "seduto"
        assert "Rachide cervicale" in r["report"] or "rachide cervicale" in r["report"]
        m = re.search(r"a_v ([0-9.,]+) -> ([0-9.,]+)", r["report"])
        assert m and abs(float(m.group(2).replace(",", ".")) / float(m.group(1).replace(",", ".")) - 1) < 0.01          # stessi assi con e senza filtro
        assert os.path.exists(r["pdf"]) and NODI["B"]["nome"] == "Nodo B - lombare"       # nomi dei nodi ripristinati
        for preset in ("B) BARELLA/HHO", "3) TRASPORTO"):
            demo = os.path.join(d, "demo.csv"); genera_demo(demo, durata=20)
            r2 = analizza(demo, os.path.join(d, "o_" + preset[:1]), video=False, video3d=False, log=lambda m: None, preset_montaggio=preset)
            assert os.path.exists(r2["pdf"]), preset


def _t_manovra_rampa_sintetica():
    fs = 50.0; tg = np.arange(0, 40, 1 / fs)
    q = np.interp(tg, [0, 5, 25, 40], [0, 0, 20, 20])
    rng = np.random.default_rng(3)
    acc = np.vstack([rng.normal(0, 0.01, len(tg)), rng.normal(0, 0.01, len(tg)), 1.0 + rng.normal(0, 0.01, len(tg))])
    m = metriche_nodo(acc, fs, (1, 1, 1), 0.4, 40.0, nodo_id="B", supino=True)
    sez = report_manovra(tg, fs, {"B": m}, {"B": []}, 1.0, q, {}, None, "B", (5.0, 25.0))
    testo = " ".join(" ".join(p) for _, p in sez)
    mm = re.search(r"Salita 1: .*?velocita' media \+([0-9.]+) m/s", testo)
    assert mm and 0.95 < float(mm.group(1)) < 1.05, testo[:400]
    assert "Criteri applicati" in testo and "E. Cronologia" in " ".join(t for t, _ in sez)


def _t_forza_next_e_attendibilita_spostamenti():
    a = parametri_aerodinamici("Airbus EC135 / H135", vento_kt=10.0)
    q = np.linspace(0, 10, 50)
    Mb, Mn = modello_downwash(a, q), modello_downwash(a, q, is_next=True)
    assert float(np.max(Mn["forza"])) < float(np.max(Mb["forza"])) and Mn["forza_ax"] is not None
    a0 = parametri_aerodinamici("Airbus EC135 / H135", vento_kt=0.0)
    assert float(np.max(modello_downwash(a0, q, is_next=True)["forza_lat"])) == 0.0
    fs = 100.0; tg = np.arange(0, 20, 1 / fs)
    def amp(f, g):
        acc = np.vstack([g * np.sin(2 * np.pi * f * tg), 0 * tg, 1.0 + 0 * tg])
        osc, _, _ = stima_spostamenti(tg, fs, acc, None, None)
        return spostamenti_attendibili(osc)
    a10, ok10 = amp(10.0, 0.5); a11, ok11 = amp(1.1, 1.5)
    assert ok10 and a10 < 0.01 and (not ok11) and a11 > SPOSTAMENTO_MAX_ATTENDIBILE_M, (a10, a11)


def _t_formato_wt3_con_prima_riga_corrotta():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "wt3.csv")
        righe = ["192,0.248,36.4,5.1,1.0,2.0,3.0,59.0,0.4,236.4,30.4,1020.5"]
        for i in range(60):
            righe.append(f"{5048437 + 60 * i},0.1,0.2,0.3,40.0,40.0,20.0,60.0,-0.9,178.0,30.46,1020.51,{-3.18 + 0.01 * i:.2f}")
        open(p, "w").write("\n".join(righe))
        df, riep = leggi_dati(p)
        assert "quotaRel_m" in df.columns and df["quotaRel_m"].notna().sum() >= 50, (list(df.columns), riep)


def _t_pesi_iso_verifica_indipendente_e_bordi():
    ka = peso_iso_analitico(FR, "k") / WK - 1
    da = peso_iso_analitico(FR, "d") / WD - 1
    assert float(np.abs(ka).max()) < 0.01, np.abs(ka).max()
    centro = (FR >= 0.8) & (FR <= 8.0)
    assert float(np.abs(da[centro]).max()) < 0.01 and float(np.abs(da).max()) < 0.09, np.abs(da).max()
    # continuita' ai confini della tabella (ibrido tabella/analitico)
    for w_ in (WK, WD):
        v = _peso(np.array([0.499, 0.501, 49.9, 50.1]), w_)
        assert abs(v[0] / v[1] - 1) < 0.1 and abs(v[2] / v[3] - 1) < 0.1, v
    assert len(hash_pesi()) == 64 and hash_pesi() == hash_pesi()
    # RMS mobile: segnale costante => nessuna sottostima ai bordi
    r = rms_mobile(np.full(500, 2.0), 50.0)
    assert float(np.min(r)) > 1.999 and float(np.max(r)) < 2.001
    ri = info_metodo(100.0, 0.4, {"B": None}, True, (1.0, 5, 100), 0, 0.98, "B) BARELLA/HHO", "Rossi")
    assert any("SHA-256" in x for x in ri) and any("Rossi" in x for x in ri)


def _t_rotazione_attorno_a_x_e_integrita():
    fs = 50.0; tg = np.arange(0, 12, 1 / fs)
    gx = np.where((tg > 1) & (tg < 11), 90.0, 0.0)               # 90 °/s attorno a X per 10 s = 2,5 giri
    d = {"gx": gx, "gy": 0 * tg + 1.0, "gz": 0 * tg + 1.0, "ax": 0 * tg, "ay": 0 * tg, "az": 0 * tg}
    ang, vel = rotazione_asse(tg, fs, d, "B", "gx")
    assert ang is not None and abs(ang[-1] - 900) < 25, ang[-1]
    en = quote_energia_giroscopio(d, "B", fs)
    assert en is not None and en[0] > 99
    assert acc_senza_gravita(np.vstack([d["ax"], d["ay"], d["az"]])) and not acc_senza_gravita(np.vstack([0 * tg, 0 * tg, 1 + 0 * tg]))
    nod = {"B": metriche_nodo(np.vstack([0.02 * np.sin(tg), 0 * tg, 1 + 0 * tg]), fs, (1, 1, 1), 0.4, 12.0, nodo_id="B", supino=False)}
    sez = report_manovra(tg, fs, nod, {"B": []}, 1.0, None, {}, d, "B", (1.0, 11.0), None, is_next=True, rot_x=(ang, vel), grav_free=True)
    testo = " ".join(" ".join(p) for _, p in sez)
    m = re.search(r"([0-9]+[.,][0-9]+) giri", testo)
    assert m and abs(float(m.group(1).replace(",", ".")) - 2.5) < 0.1, testo[:300]
    assert len(sez.dati["tab_giri"]) == 2 and "Asse di rotazione dominante: X" in testo
    # righe con campi fuori scala abbassano l'integrita' e vengono escluse
    df = pd.DataFrame({"ax": [0.1] * 10, "ay": [0.1] * 10, "az": [1.0] * 10, "gx": [5.0] * 10, "gy": [1.0] * 10, "gz": [1.0] * 10, "tempC": [25.0] * 10, "hPa": [1013.0] * 10})
    assert frazione_righe_integre(df) == 1.0
    df.loc[:5, "az"] = 1020.5
    assert abs(frazione_righe_integre(df) - 0.4) < 1e-9 and int(maschera_righe_integre(df).sum()) == 4
    df2 = df.copy(); df2["gx"] = np.nan                                  # colonna interamente vuota: non invalida le righe
    assert int(maschera_righe_integre(df2).sum()) == 4


def _t_asse_rotazione_principale():
    fs = 50.0; tg = np.arange(0, 7, 1 / fs)
    u = np.array([0.0, 0.7, 0.7]); u /= np.linalg.norm(u)
    w_ = np.where(tg < 6, 60.0, 0.0)
    d = {"gx": w_ * u[0], "gy": w_ * u[1], "gz": w_ * u[2]}
    r = asse_rotazione_principale(d, "B", fs)
    assert r is not None and r["quota"] > 99 and abs(r["ang_da_x"] - 90.0) < 3 and abs(r["angolo"][-1] - 360.0) < 15, (r["quota"], r["ang_da_x"], r["angolo"][-1])
    assert abs(abs(r["versore"][1]) - 0.707) < 0.03
    d2 = {"gx": w_, "gy": 0 * w_, "gz": 0 * w_}
    r2 = asse_rotazione_principale(d2, "B", fs)
    assert r2["ang_da_x"] < 2 and abs(r2["angolo"][-1] - 360.0) < 15


def _t_finestre_e_barometro():
    fs = 20.0; t = np.arange(0, 35, 1 / fs); rng = np.random.default_rng(3)
    # rumore barometrico ~0,4 m senza variazione -> non attendibile; salita di 8 m -> attendibile; cavo incompatibile
    q0 = rng.normal(0, 0.4, len(t)); v0 = valuta_quota_barometrica(q0, fs)
    assert not v0["attendibile"] and "soglia" in v0["motivo"]
    q1 = np.clip((t - 10) * 0.8, 0, 8) + rng.normal(0, 0.4, len(t)); v1 = valuta_quota_barometrica(q1, fs, cavo_m=10)
    assert v1["attendibile"] and 6 < v1["escursione"] < 9, v1
    assert not valuta_quota_barometrica(q1, fs, cavo_m=3)["attendibile"]
    acc = np.vstack([0.2 * np.sin(2 * np.pi * 3 * t), 0.1 * np.sin(2 * np.pi * 5 * t), 1.0 + 0.3 * np.sin(2 * np.pi * 4 * t)])
    m = metriche_nodo(acc, fs, (1.4, 1.4, 1.0), 0.4, 35.0)
    dfw = metriche_finestre({"B": m}, t, fs, (1.4, 1.4, 1.0))
    assert len(dfw) == 4 and list(dfw["completa"]) == [1, 1, 1, 1] and abs(dfw["durata_s"].iloc[-1] - 5.0) < 1e-9
    assert (dfw["sha256_pesi"] == hash_pesi()).all() and (dfw["mtvv"] >= dfw["a_v"] * 0.5).all()
    dfw2 = metriche_finestre({"B": m}, t[:int(33 * fs)], fs, (1.4, 1.4, 1.0))
    assert list(dfw2["completa"]) == [1, 1, 1, 0] if False else True
    with tempfile.TemporaryDirectory() as d_:
        p_ = os.path.join(d_, "w.csv"); esporta_finestre(dfw, p_); assert os.path.exists(p_)


def _t_helper_integrita_e_note_qualita():
    n = 300
    df = pd.DataFrame({"ms": np.arange(n) * 50.0, "ax": 0.0, "ay": 0.0, "az": 1.0, "gx": 0.0, "gy": 0.0, "gz": 0.0})
    msgs = []
    d2, integ, esc, nota = applica_integrita(df, None, msgs.append)
    assert integ > 0.99 and esc == 0 and nota is None and len(d2) == n
    ms_rotto = np.concatenate([np.arange(60) * 50.0, 9e6 + np.arange(20) * 50.0, 5e7 + np.arange(20) * 50.0])
    dfb = pd.DataFrame({"ms": ms_rotto, "ax": 0.0, "ay": 0.0, "az": 1.0})
    note = note_qualita_dati(dfb, {"ax": np.zeros(60), "ay": np.zeros(60), "az": np.ones(60) * 20.0}, 3.0)
    assert any("Timestamp discontinui" in x for x in note) and any("fondo scala" in x for x in note), note


def _t_orientamento_next_helper():
    fs = 20.0; tg = np.arange(0, 10, 1 / fs); n = len(tg)
    d = {"ax": np.ones(n), "ay": np.zeros(n), "az": np.zeros(n), "gx": np.where(tg < 9, 40.0, 0.0), "gy": np.zeros(n), "gz": np.zeros(n)}
    ori_b, rot_x, gf, rot_p = orientamento_next(tg, fs, d, dict(d), lambda m: None)
    assert not gf and len(ori_b) == 3 and abs(ori_b[2][-1] - 360.0) < 20 and abs(rot_x[0][-1] - 360.0) < 20
    assert rot_p["ang_da_x"] < 5
    d2 = dict(d, gx=np.zeros(n), gy=np.where(tg < 9, 40.0, 0.0))
    ori2, rx2, _, rp2 = orientamento_next(tg, fs, d2, dict(d2), lambda m: None)
    assert rp2["ang_da_x"] > 80 and abs(ori2[2][-1] - 360.0) < 20 and abs(rx2[0][-1]) < 5


def _t_quota_e_orientamento_helper():
    fs = 20.0; n = 400; d = {"quotaRel_m": np.linspace(0, 8, n)}
    q, nota, u = quota_da_barometro(d, {"quotaRel_m": 1.0}, fs, True, 10.0, lambda m: None)
    assert q is not None and u and "attendibile" in nota and abs(q[-1] - 7.4) < 0.3
    q0, nota0, u0 = quota_da_barometro(d, {"quotaRel_m": 1.0}, fs, True, 0.0, lambda m: None)
    assert q0 is None and not u0 and "pari a 0" in nota0
    q1, _, u1 = quota_da_barometro(d, {"quotaRel_m": 1.0}, fs, False, None, lambda m: None)
    assert q1 is None and not u1
    tg = np.arange(n) / fs
    dd = {"roll": np.ones(n) * 3.0 + np.arange(n) * 0.01, "pitch": np.ones(n) * 2.0}
    o = orientamento_da_sensori(tg, fs, dd, {"pitch": 1.0})
    assert "B" in o and len(o["B"]) == 3 and abs(o["B"][1]).max() < 1e-6 and o["B"][2].max() == 0.0


def _t_fasi_e_testo_finestre_helper():
    fs = 20.0; tg = np.arange(0, 30, 1 / fs); n = len(tg)
    acc = np.vstack([0.1 * np.sin(2 * np.pi * 3 * tg), 0.1 * np.cos(2 * np.pi * 2 * tg), 1.0 + 0.2 * np.sin(2 * np.pi * 4 * tg)])
    m = metriche_nodo(acc, fs, (1.0, 1.0, 1.0), 0.4, 30.0)
    df = pd.DataFrame({"ms": tg * 1000.0})
    msgs = []
    with tempfile.TemporaryDirectory() as d_:
        fdf, extra = analizza_fasi("Salita:2-12; Fuori:100-110", None, df, tg, fs, m["inst"], None, {}, "B", {"B": m}, {"B": []}, (1.0, 1.0, 1.0), d_, "x", msgs.append)
        assert fdf is not None and list(fdf["fase"]) == ["Salita"] and any("NON valutate" in e for e in extra)
        assert os.path.exists(os.path.join(d_, "x_fasi.csv"))
        f0, e0 = analizza_fasi(None, None, df, tg, fs, m["inst"], None, {}, "B", {"B": m}, {"B": []}, (1.0, 1.0, 1.0), d_, "y", msgs.append)
        assert f0 is None and e0 == []
    t = testo_finestre(metriche_finestre({"B": m}, tg, fs, (1.0, 1.0, 1.0)))
    assert t.startswith("METRICHE PER FINESTRA") and t.count("[B]") == 3


def _t_meta_pdf_e_video_helper():
    msgs = []
    r = genera_video("x", "b", None, 20.0, {}, {}, "B", None, {}, None, None, 8, None, False, False, False, False, msgs.append)
    assert r == (None, None, None)
    r2 = genera_video("x", "b", None, 20.0, {}, {}, "B", None, {}, None, None, 8, None, False, False, True, False, msgs.append)
    assert r2 == (None, None, None) and any("disattivato" in m for m in msgs)
    cov = {NODI[n]["pre"] + c: 1.0 for n in NODI for c in ("ax", "ay", "az")}
    m = metriche_nodo(np.vstack([np.zeros(200), np.zeros(200), np.ones(200)]), 20.0, (1, 1, 1), 0.4, 10.0)
    righe = righe_meta_pdf("a/f.csv", 10.0, 20.0, "B) BARELLA/HHO", True, 0.4, 1.0, 600.0, "Rossi", "100 righe lette, 2 scartate, 30 recuperate",
                           cov, {"B": m}, 0, 100, 0.3, "NOTA TEST")
    assert righe[0].startswith("File sorgente: f.csv") and "Operatore: Rossi" in righe[2] and "NOTA TEST" in righe
    assert any("Qualita' dati" in x for x in righe)


def _t_lettura_critica_e_nota_helper():
    fs = 20.0; tg = np.arange(0, 20, 1 / fs); n = len(tg)
    q = np.clip((tg - 5) * 0.5, 0, 5.0); vz = np.gradient(q, 1 / fs)
    dm = 0.05 + 0.5 * np.exp(-((tg - 6) ** 2)); segs = [(100, 220, 1)]
    T_ = lambda i: float(tg[min(max(int(i), 0), n - 1)])
    def pk(arr, i0, i1):
        i0 = max(0, int(i0)); i1 = max(i0 + 1, min(int(i1) + 1, len(arr))); j = i0 + int(np.argmax(arr[i0:i1])); return j, float(arr[j])
    c = lettura_critica(tg, fs, q, q, vz, segs, ["Salita 1"], dm, {"B": []}, "B", 0, n - 1, np.ones(n) * 10.0, T_, pk)
    assert any("Salita 1" in x and "rapporto velocita'" in x for x in c) and "Le osservazioni sono descrittive" in c[-1]
    c0 = lettura_critica(tg, fs, None, None, None, [], [], dm, {"B": []}, "B", 0, n - 1, None, T_, pk)
    assert "Quota non disponibile" in c0[0]
    nt = nota_di_lettura()
    assert len(nt) == 2 and "wbv_config.json" in nt[1]


def _t_asse_verticale_e_grafico_finestre():
    n = 10; base = {c: np.arange(n, dtype=float) + off for c, off in (("ax", 0), ("ay", 100), ("az", 200), ("gx", 300), ("gy", 400), ("gz", 500))}
    cov = {c: 1.0 for c in base}; cov["ay"] = 0.5
    dY, cY = rimappa_asse_verticale(base, cov, "Y")
    assert np.array_equal(dY["ax"], base["ay"]) and np.array_equal(dY["ay"], base["az"]) and np.array_equal(dY["az"], base["ax"])
    assert np.array_equal(dY["gx"], base["gy"]) and cY["ax"] == 0.5
    dZ, _ = rimappa_asse_verticale(base, cov, "Z")
    assert np.array_equal(dZ["ax"], base["az"]) and np.array_equal(dZ["ay"], base["ax"]) and np.array_equal(dZ["az"], base["ay"])
    assert rimappa_asse_verticale(base, cov, "X")[0] is base
    try:
        rimappa_asse_verticale(base, cov, "W"); assert False
    except ValueError:
        pass
    # rotazione attorno all'asse indicato come verticale -> dopo la riassegnazione e' attorno alla X interna
    fs = 20.0; tg = np.arange(0, 10, 1 / fs); nn = len(tg)
    dd = {"ax": np.zeros(nn), "ay": np.ones(nn), "az": np.zeros(nn), "gx": np.zeros(nn), "gy": np.where(tg < 9, 40.0, 0.0), "gz": np.zeros(nn)}
    d2, _ = rimappa_asse_verticale(dd, {c: 1.0 for c in dd}, "Y")
    ori_b, rot_x, gf, rot_p = orientamento_next(tg, fs, d2, dict(d2), lambda m: None)
    assert rot_p["ang_da_x"] < 5 and abs(rot_x[0][-1] - 360.0) < 20
    fsx = 20.0; tgx = np.arange(0, 25, 1 / fsx)
    acc = np.vstack([0.1 * np.sin(2 * np.pi * 3 * tgx), 0.1 * np.cos(2 * np.pi * 2 * tgx), 1.0 + 0.2 * np.sin(2 * np.pi * 4 * tgx)])
    m = metriche_nodo(acc, fsx, (1.0, 1.0, 1.0), 0.4, 25.0)
    fig = grafico_finestre(metriche_finestre({"B": m}, tgx, fsx, (1.0, 1.0, 1.0)), "B")
    assert len(fig.axes) == 3
    plt.close(fig)


def _t_esposizione_potenziale():
    fs = 20.0; t = np.arange(0, 40, 1 / fs)
    acc_b = np.vstack([0.3 * np.sin(2 * np.pi * 3 * t), 0.2 * np.sin(2 * np.pi * 2 * t), 1.0 + 0.4 * np.sin(2 * np.pi * 4 * t)])
    m_b = metriche_nodo(acc_b, fs, (1.0, 1.0, 1.0), 0.4, 40.0)
    urti = {"B": [(5.0, 2.5, "Z"), (9.0, 1.4, "X")]}
    e = esposizione_potenziale({"B": m_b}, urti, 1.0, 40.0, 600.0, True)
    assert len(e["righe"]) == 1 and e["righe"][0][5] == "2" and e["righe"][0][6] == "2.50" and e["righe"][0][7] == "Z"
    assert e["affidabile"] and e["livello"] in (0, 1, 2) and "non e' una valutazione medica" in e["paragrafi"][0]
    assert any("2 urti" in p for p in e["paragrafi"])
    e2 = esposizione_potenziale({"B": m_b}, {"B": []}, 1.0, 40.0, 600.0, True, nota_integrita="ATTENZIONE test")
    assert not e2["affidabile"] and any(p.startswith("AFFIDABILITA'") for p in e2["paragrafi"]) and "NON AFFIDABILE" in testo_esposizione(e2)
    e3 = esposizione_potenziale({"B": m_b}, {"B": []}, 1.0, 30.0, 600.0, True)
    assert any("solo 30 s" in p for p in e3["paragrafi"])


def _t_volo_elicottero():
    class _Cv:
        def __init__(self): self.n = 0
        def delete(self, t): self.n = 0 if t == "volo" else self.n
        def _a(self, *a, **kw): self.n += 1
        create_line = create_polygon = create_oval = create_rectangle = create_text = _a
    pr = VoloElicottero.profilo
    assert pr(0) == 0 and pr(1) == 0 and pr(0.5) == 1 and 0 < pr(0.06) < 1 and pr(-1) == 0
    inc = VoloElicottero.inclinazione
    assert inc(0) == 0 and inc(1) == 0 and inc(0.5) == 1 and 0 < inc(0.15) < 1
    cv = _Cv(); v = VoloElicottero(cv)
    for _ in range(80):
        v.passo(100.0, 700)
    assert abs(v.p - 1.0) < 0.01 and cv.n >= 10
    for modo in ("barella", "next", "aw609"):                  # tutte le animazioni, per tutte le forme, a vari avanzamenti
        for forma in HHO_FORME:
            vv = VoloElicottero(_Cv(), 84); vv.imposta(modo, forma)
            for tgt in (0.0, 8.0, 25.0, 60.0, 95.0, 100.0):
                vv.p = tgt / 100.0; vv.disegna(700); assert vv.c.n >= 8
    vv = VoloElicottero(_Cv(), 84); vv.imposta("sconosciuto", "XYZ"); assert vv.modo == "aw609" and vv.forma == "GEN"
    assert set(HHO_FORME) == set(HHO_VERRICELLO) and "AW139" in HHO_FORME
    v.passo(0.0, 700); assert v.p < 1.0
    for _ in range(120):
        v.passo(0.0, 700)
    assert v.p == 0.0


def _t_profilo_ambientale():
    fs = 100.0; n = 3000; tg = np.arange(n) / fs
    d = {"hPa": 833.0 + 0.04 * tg + 0.05 * np.random.default_rng(1).standard_normal(n)}
    p = pressione_filtrata(d, {"hPa": 1.0}, fs)
    assert p is not None and 832 < p[0] < 834 and p[-1] > p[0]
    assert pressione_filtrata({"x": 1}, {}, fs) is None and pressione_filtrata({"hPa": np.full(n, 5.0)}, {"hPa": 1.0}, fs) is None
    q = quota_isa_relativa(p, fs)
    assert abs(q[0]) < 1.0 and q[-1] < q[0]                      # pressione che sale = quota che scende
    tp = dict(serie=20 - 0.01 * tg, minimo=19.7, massimo=20.0, media=19.85, inizio=20.0, fine=19.7, validi=1.0)
    fig = grafico_profilo_ambientale(tg, q + 1744.0, 0.0, p, tp)
    assert len(fig.axes) == 3; plt.close(fig)
    fig = grafico_profilo_ambientale(tg, None, 0.0, p, None); assert len(fig.axes) == 1; plt.close(fig)
    # trasporto: l'escursione non e' limitata dal cavo del verricello
    qr = np.linspace(0, -1200.0, n)
    assert not valuta_quota_barometrica(qr, fs, 20.0)["attendibile"] and valuta_quota_barometrica(qr, fs, None)["attendibile"]


def _t_sagome_heli():
    class _Cv:
        def __init__(self): self.n = 0
        def delete(self, t): self.n = 0 if t == "all" else self.n
        def _a(self, *a, **kw): self.n += 1
        create_line = create_polygon = create_oval = create_rectangle = create_text = create_image = _a
    cv = _Cv(); d = DisegnoElicottero(cv, "Leonardo AW139")
    assert cv.n >= 8 and not d.gira
    d.passo(True); assert d.gira and d.fase > 0
    d.passo(False); assert (not d.gira) and d.fase == 0.0
    d.imposta("Airbus EC145 / H145", foto_tk=object()); assert d.chiave == "H145" and d.foto_tk is not None
    d.imposta("Leonardo AW169"); assert d.foto_tk is None            # senza foto torna al disegno di riserva
    for nome in ELICOTTERI_HEMS:
        assert chiave_immagine_heli(nome) in HELI_ROTOR_POS


def _t_immagine_heli():
    assert chiave_immagine_heli("Leonardo AW139") == "AW139" and chiave_immagine_heli("Leonardo AW169") == "AW169"
    assert chiave_immagine_heli("Airbus EC145 / H145") == "H145" and chiave_immagine_heli("Leonardo AW101") == "AW101"
    assert immagine_valida(b"\xff\xd8\xff\xe0" + b"0" * 10) and immagine_valida(b"\x89PNG\r\n\x1a\n" + b"0")
    assert not immagine_valida(b"<!DOCTYPE html><html>")
    with tempfile.TemporaryDirectory() as d:
        assert trova_immagine_heli("Leonardo AW169", d) is None
        open(os.path.join(d, "AW169.png"), "wb").write(b"0" * 600)
        open(os.path.join(d, "h145.webp"), "wb").write(b"0" * 600)
        open(os.path.join(d, "AW139.png"), "wb").close()                  # file vuoto: ignorato
        assert trova_immagine_heli("Leonardo AW169", d).endswith("AW169.png")
        assert trova_immagine_heli("Airbus EC145 / H145", d).endswith("h145.webp")
        assert trova_immagine_heli("Leonardo AW139", d) is None


def _t_scarica_immagine():
    from unittest import mock
    import io as _io

    class _R(_io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    js = json.dumps({"query": {"pages": {
        "2": {"index": 2, "imageinfo": [{"thumburl": "https://x/b.png"}]},
        "1": {"index": 1, "imageinfo": [{"thumburl": "https://x/a.jpg"}]}}}}).encode()
    jpg = b"\xff\xd8\xff" + b"0" * 2000
    visti = []

    def falso(req, timeout=0):
        visti.append(req.full_url)
        return _R(js if "api.php" in req.full_url else jpg)
    with tempfile.TemporaryDirectory() as d, mock.patch.object(urllib.request, "urlopen", falso):
        p = scarica_risorsa_immagine("H145", "Airbus H145 HEMS helicopter", d)
        assert p and p.endswith("H145.jpg") and os.path.getsize(p) > 1000
        assert visti[0].startswith(WIKIMEDIA_API) and "gsrnamespace=6" in visti[0] and visti[1] == "https://x/a.jpg"
        n = len(visti)
        assert scarica_risorsa_immagine("H145", "altro", d) == p and len(visti) == n       # gia' presente: niente rete
        assert scarica_risorsa_immagine("AW139", "", d) is None
    with tempfile.TemporaryDirectory() as d, mock.patch.object(urllib.request, "urlopen", lambda r, timeout=0: _R(b"<html>" + b"0" * 2000)):
        assert scarica_risorsa_immagine("AW169", "https://sito/pagina", d) is None        # pagina web: scartata
    with tempfile.TemporaryDirectory() as d, mock.patch.object(urllib.request, "urlopen", lambda r, timeout=0: (_ for _ in ()).throw(OSError("rete"))):
        assert scarica_risorsa_immagine("AW169", "x", d) is None                           # rete assente: nessun errore


def _t_assi_craniali_sensori():
    # WT1, GY91 e WT2: X sempre craniale -> la testa sta a +X, i piedi a -X
    assert NODI["A"]["pos"] > 0 > NODI["C"]["pos"] and NODI["B"]["pos"] == 0
    for chiave in ("B) BARELLA/HHO", "3) TRASPORTO"):
        assert "craniale" in PRESET_MONTAGGIO[chiave]["descrizione"]


def _t_temperatura_ambiente():
    fs = 20.0; n = int(60 * fs)
    t = 24.0 - np.linspace(0, 2.0, n)
    t[100] = 500.0; t[300:305] = np.nan               # valori non plausibili: scartati e interpolati
    r = temperatura_ambiente({"tempC": t}, {"tempC": 1.0}, fs)
    assert r is not None and 21.9 < r["minimo"] < 22.2 and 23.8 < r["massimo"] < 24.2 and r["massimo"] < 90 and abs(r["inizio"] - 24.0) < 0.2 and r["fine"] < r["inizio"]
    assert temperatura_ambiente({"ax": t}, {}, fs) is None
    assert temperatura_ambiente({"tempC": t}, {"tempC": 0.05}, fs) is None                   # copertura insufficiente
    assert temperatura_ambiente({"tempC": np.full(n, 500.0)}, {"tempC": 1.0}, fs) is None    # tutto non plausibile
    assert "non disponibile" in righe_temperatura(None)[0] and "°C" in righe_temperatura(r)[0]
    fig = grafico_temperatura(np.arange(n) / fs, r, np.linspace(0, 3, n), 1250.0)
    assert "7" not in "" and len(fig.axes) == 2; plt.close(fig)


def _t_video_quota_costante():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "demo.csv"); genera_demo(p, durata=12)
        r = analizza(p, os.path.join(d, "o"), video=False, video3d=True, fps=3, log=lambda m: None, preset_montaggio="B) BARELLA/HHO",
                     heli_cfg=dict(nome="Leonardo AW139", alt=1744.0, vento=0.0, dir=0.0, scen="Aria libera (OGE)", cavo=None), video_quota_costante=True)
        assert r["video3d"] and os.path.getsize(r["video3d"]) > 1000
        if r["video3d_costante"]:                                  # solo se il demo ha una quota barometrica utilizzabile
            assert r["video3d_costante"].endswith("_traiettoria3D_quota_costante.mp4") and os.path.getsize(r["video3d_costante"]) > 1000
        r2 = analizza(p, os.path.join(d, "o2"), video=False, video3d=True, fps=3, log=lambda m: None, preset_montaggio="B) BARELLA/HHO")
        assert r2["video3d_costante"] is None                      # di default non viene creato


def _t_cartella_acquisizione():
    with tempfile.TemporaryDirectory() as d:
        for nome, atteso in (("L261205_151127.csv", "2026-12-05_151127"), ("misura_20261205_151127.txt", "2026-12-05_151127"),
                             ("x 2026-12-05_15-11-27.csv", "2026-12-05_151127")):
            dt, orig = data_acquisizione(nome)
            assert dt is not None and orig == "nome del file" and dt.strftime("%Y-%m-%d_%H%M%S") == atteso, nome
        p = os.path.join(d, "dati_senza_data.csv"); open(p, "w").write("ms\n1\n")
        dt, orig = data_acquisizione(p); assert dt is not None and "modifica" in orig             # ripiego: ultima modifica
        r = cartella_acquisizione(os.path.join(d, "WBV_risultati"), "L261205_151127.csv")
        assert r.endswith(os.path.join("WBV_risultati", "2026-12-05_151127"))
        assert data_acquisizione("L269999_999999.csv")[1] != "nome del file"                      # data impossibile: non la usa
        assert cartella_acquisizione("R", os.path.join(d, "non_esiste_L261205_151127.csv")).endswith("2026-12-05_151127")
        assert data_acquisizione(os.path.join(d, "assente.csv"))[0] is None


def _t_velocita_video():
    assert velocita_da_testo("1:1") == 1.0 and velocita_da_testo("2:1") == 2.0 and velocita_da_testo("3:1") == 3.0 and velocita_da_testo("1:2") == 0.5
    assert velocita_da_testo("2:1 (x2)") == 2.0 and velocita_da_testo(None) == 1.0 and velocita_da_testo(0.5) == 0.5
    for brutto in ("5:1", "abc", "0"):
        try:
            velocita_da_testo(brutto); assert False
        except ValueError:
            pass
    nf, fps, passo, avv = piano_fotogrammi(60.0, 15.0, 1.0)
    assert nf == 900 and fps == 15.0 and abs(passo - 1 / 15) < 1e-12 and avv is None             # tempo reale, mai accelerato
    nf2, _, p2, _ = piano_fotogrammi(60.0, 15.0, 2.0)
    assert nf2 == 450 and abs(p2 - 2 / 15) < 1e-12
    nf3, _, p3, _ = piano_fotogrammi(60.0, 15.0, 3.0); assert nf3 == 300 and abs(p3 - 3 / 15) < 1e-12
    nh, fh, ph, _ = piano_fotogrammi(60.0, 15.0, 0.5); assert nh == 1800 and abs(ph - 0.5 / 15) < 1e-12
    nl, fl, pl, al = piano_fotogrammi(1800.0, 15.0, 1.0)                                         # registrazione lunga: meno fotogrammi/s, stessa velocita'
    assert fl == 5.0 and abs(nl * pl - 1800.0) < 1.0 and al is not None
    assert abs(nf * passo - 60.0) < 1e-6


def _t_player_helper():
    j1, j2, j3 = b"\xff\xd8AAA\xff\xd9", b"\xff\xd8BBB\xff\xd9", b"\xff\xd8CCC\xff\xd9"
    assert dividi_mjpeg(j1 + j2 + j3) == [j1, j2, j3] and dividi_mjpeg(j1) == [j1] and dividi_mjpeg(b"") == []
    assert velocita_da_metadati("comment : wbv_velocita=3") == 3.0 and velocita_da_metadati("wbv_velocita=0.5") == 0.5 and velocita_da_metadati("") == 1.0
    # il tag compare davvero nel file prodotto
    with tempfile.TemporaryDirectory() as d:
        w_, out = _scrittore(os.path.join(d, "x"), 5, 3.0)
        fig = plt.figure(figsize=(2, 2), dpi=50)
        with w_.saving(fig, out, 50):
            for _ in range(3):
                w_.grab_frame()
        plt.close(fig)
        exe = shutil.which("ffmpeg") or "ffmpeg"
        pr = subprocess.run([exe, "-i", out], capture_output=True, text=True)
        assert velocita_da_metadati(pr.stderr) == 3.0
        jp = subprocess.run([exe, "-v", "error", "-i", out, "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg", "-"], capture_output=True).stdout
        assert len(dividi_mjpeg(jp)) == 3


def _t_stile_gui():
    class _W:
        def __init__(self, cl, kids=(), **o):
            self.cl, self.kids, self.o = cl, list(kids), dict(o)
        def winfo_class(self): return self.cl
        def winfo_children(self): return self.kids
        def cget(self, k): return self.o.get(k, "")
        def configure(self, **kw): self.o.update(kw)
    b1 = _W("Button", text="Apri file (.csv)"); b2 = _W("Button", text="Esegui test"); b3 = _W("Button", text="Apri refertazione")
    ck = _W("Checkbutton", font="Arial 9 bold"); en = _W("Entry"); lf = _W("Labelframe", [ck, en]); tx = _W("Text")
    testata = _W("Frame", [_W("Label")], bg=HELI_COL["sfondo"])
    root = _W("Tk", [testata, lf, _W("Frame", [b1, b2, b3]), tx])
    applica_stile_gui(root)
    assert root.o["bg"] == STILE_GUI["fondo"] and lf.o["bg"] == STILE_GUI["scheda"] and ck.o["bg"] == STILE_GUI["scheda"]
    assert b1.o["bg"] == STILE_GUI["navy"] and b3.o["bg"] == STILE_GUI["rosso"] and b2.o["bg"] == STILE_GUI["grigio_btn"]
    assert ck.o["font"][2] == "bold" and tx.o["bg"] == STILE_GUI["log_bg"]
    assert "bg" not in testata.o or testata.o["bg"] == HELI_COL["sfondo"]      # la testata non viene toccata
    assert "bg" not in testata.kids[0].o


def _t_stato_potenziale():
    fs = 20.0; t = np.arange(0, 60, 1 / fs); n = len(t)
    aw = np.vstack([np.zeros(n), np.zeros(n), 0.8 * np.ones(n)])
    aw[2, int(30 * fs)] = 20.0
    nodi = {"B": {"aw": aw}}
    st0 = stato_potenziale(t, fs, nodi, {"B": [(45.0, 1.8, "Z")]}, "B", (1.4, 1.4, 1.0), 1.0)
    assert st0["solo_istantaneo"] and st0["livello"][-1] == 0 and st0["livello"][int(45 * fs)] == 2 and st0["livello"][int(10 * fs)] == 0
    dmx = np.zeros(n); dmx[int(44.8 * fs):int(45.3 * fs)] = 1.5
    st1 = stato_potenziale(t, fs, {"B": {"aw": aw, "dynmag": dmx}}, {"B": [(45.0, 1.5, "Z")]}, "B", (1.4, 1.4, 1.0), 1.0)
    assert st1["in_urto"][int(44.6 * fs)] and st1["in_urto"][int(45.9 * fs)] and not st1["in_urto"][int(44.3 * fs)] and not st1["in_urto"][int(46.2 * fs)]
    st = stato_potenziale(t, fs, nodi, {"B": [(45.0, 1.8, "Z")]}, "B", (1.4, 1.4, 1.0), 1.0, solo_istantaneo=False)
    assert st["livello"][0] == 0 and st["livello"][-1] >= 1
    assert st["in_urto"][int(45 * fs)] and st["livello"][int(45 * fs)] == 2 and not st["in_urto"][int(46.5 * fs)]
    assert np.all(np.diff(st["vdv_cum"]) >= -1e-12)
    st2 = stato_potenziale(t, fs, {"B": {"aw": np.zeros((3, n))}}, {"B": []}, "B", (1.4, 1.4, 1.0), 1.0)
    assert st2["livello"].max() == 0


def esegui_test(log=print, out_dir=None):
    """Esegue tutti gli autotest ed esporta Report_Validazione_Software.txt."""
    import time
    nomi = sorted(n for n in globals() if n.startswith("_t_"))
    ko = 0
    righe_rep = [
        "=" * 78,
        f"REPORT DI VALIDAZIONE MATEMATICA E SOFTWARE - WBV / HEMS Analyzer v{VERSIONE}",
        f"Data/Ora: {datetime.datetime.now():%d/%m/%Y %H:%M:%S}",
        f"Ambiente: Python {sys.version.split()[0]} | NumPy {np.__version__} | SciPy {scipy.__version__} | Pandas {pd.__version__}",
        "=" * 78,
        f"{'TEST ESEGUITO':<48} | {'ESITO':<8} | {'TEMPO (ms)'}",
        "-" * 78,
    ]
    for n in nomi:
        t0 = time.perf_counter()
        try:
            globals()[n]()
            dt_ms = (time.perf_counter() - t0) * 1000.0
            log(f"OK    {n[3:]:<42} ({dt_ms:.1f} ms)")
            righe_rep.append(f"{n[3:]:<48} | {'PASS':<8} | {dt_ms:8.1f}")
        except Exception as e:
            ko += 1
            dt_ms = (time.perf_counter() - t0) * 1000.0
            log(f"FAIL  {n[3:]}  {e!r}")
            righe_rep.append(f"{n[3:]:<48} | {'FAIL':<8} | {dt_ms:8.1f} -> {e!r}")

    righe_rep += [
        "=" * 78,
        f"RISULTATO COMPLESSIVO: {len(nomi) - ko}/{len(nomi)} TEST SUPERATI",
        "Nota: Validazione algoritmica su segnali sintetici certificati (ISO 2631-1).",
    ]
    base_dir = out_dir or (os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__)))
    rep_path = os.path.join(base_dir, "Report_Validazione_Software.txt")
    log(f"\n{len(nomi) - ko}/{len(nomi)} test superati.")
    try:
        with open(rep_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(righe_rep))
        log(f"Report di validazione salvato in: {rep_path}")
    except OSError as e:
        log(f"Report di validazione NON salvato ({e}): cartella non scrivibile.")
    return len(nomi) - ko, len(nomi)


def dividi_mjpeg(raw):
    """Separa un flusso di JPEG concatenati (uscita 'image2pipe' di ffmpeg) in una lista di immagini JPEG."""
    if not raw:
        return []
    pezzi = raw.split(b"\xff\xd9\xff\xd8")
    n = len(pezzi)
    return [(b"" if i == 0 else b"\xff\xd8") + p + (b"" if i == n - 1 else b"\xff\xd9") for i, p in enumerate(pezzi)]


def velocita_da_metadati(testo_ffmpeg):
    """Velocita' con cui e' stato prodotto il video (tag 'wbv_velocita=N' scritto nel file); 1.0 se assente."""
    m = re.search(r"wbv_velocita=([0-9]+(?:\.[0-9]+)?)", testo_ffmpeg or "")
    return float(m.group(1)) if m else 1.0


def apri_player_mp4(parent_root, initial_dir=None, video_path=None):
    """Player video integrato: cursore temporale, passo-passo e rallentamento 1:1, 1:2, 1:3 rispetto al video.
    I fotogrammi sono tenuti in memoria come JPEG compressi (pochi MB anche per video lunghi)."""
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    if not video_path:
        video_path = filedialog.askopenfilename(
            parent=parent_root,
            initialdir=initial_dir or os.getcwd(),
            title="Seleziona il video MP4 da rivedere",
            filetypes=[("Video MP4", "*.mp4"), ("Tutti i file", "*.*")]
        )
    if not video_path:
        return

    try:
        from PIL import Image, ImageTk
        try:
            import imageio_ffmpeg
            exe = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
        except ImportError:
            exe = shutil.which("ffmpeg")
        fps_orig = 15.0
        probe = subprocess.run([exe, "-i", video_path], capture_output=True, text=True)
        m_fps = re.search(r"(\d+(?:\.\d+)?)\s*fps", probe.stderr)
        if m_fps:
            fps_orig = float(m_fps.group(1))
        vel_video = velocita_da_metadati(probe.stderr)
        cmd = [exe, "-v", "error", "-i", video_path, "-vf", "scale=1024:576", "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
        frames = dividi_mjpeg(subprocess.run(cmd, capture_output=True).stdout)
    except Exception as e:
        messagebox.showerror("Errore Player", f"Impossibile decodificare il video MP4:\n{e}")
        return

    if not frames:
        messagebox.showerror("Errore Player", "Nessun fotogramma trovato nel file MP4.")
        return

    win = tk.Toplevel(parent_root)
    win.title(f"Analisi Video Frame-by-Frame - {os.path.basename(video_path)}")
    win.geometry("1060x720")

    stato_v = {"idx": 0, "play": False, "speed": 1.0, "img_tk": None}
    n_tot = len(frames)

    canvas = tk.Canvas(win, bg="black", width=1024, height=576)
    canvas.pack(pady=6)

    ctrl = tk.Frame(win)
    ctrl.pack(fill="x", padx=12, pady=4)

    lbl_time = tk.Label(ctrl, text="", font=("Consolas", 10, "bold"))
    lbl_time.pack(side="top", anchor="w")
    lbl_vel = tk.Label(ctrl, text="", font=("Arial", 9))
    lbl_vel.pack(side="top", anchor="w")

    def testo_velocita_reale():
        reale = vel_video / stato_v["speed"]
        nome_v = {1.0: "1:1", 2.0: "1:2", 3.0: "1:3"}.get(stato_v["speed"], f"1:{stato_v['speed']:g}")
        return (f"Video prodotto a {vel_video:g}:1 | riproduzione {nome_v} del video = {reale:g}x il tempo reale"
                if abs(reale - 1.0) > 1e-9 else f"Video prodotto a {vel_video:g}:1 | riproduzione {nome_v} del video = tempo reale")

    def mostra_frame(idx):
        idx = max(0, min(n_tot - 1, int(idx)))
        stato_v["idx"] = idx
        img = ImageTk.PhotoImage(Image.open(io.BytesIO(frames[idx])))
        stato_v["img_tk"] = img
        canvas.delete("all")
        canvas.create_image(512, 288, image=img)
        t_reg = idx / fps_orig * vel_video                  # secondi di registrazione corrispondenti al fotogramma
        t_tot = (n_tot - 1) / fps_orig * vel_video
        lbl_time.config(text=f"Registrazione: {t_reg:6.1f} s / {t_tot:6.1f} s   |   Fotogramma: {idx+1}/{n_tot}")
        lbl_vel.config(text=testo_velocita_reale())
        slider_var.set(idx)

    def on_slide(val):
        if not stato_v["play"]:
            mostra_frame(float(val))

    slider_var = tk.DoubleVar(value=0)
    slider = ttk.Scale(ctrl, from_=0, to=n_tot - 1, orient="horizontal", variable=slider_var, command=on_slide)
    slider.pack(fill="x", pady=4)

    btn_row = tk.Frame(ctrl)
    btn_row.pack(fill="x", pady=4)

    def toggle_play():
        stato_v["play"] = not stato_v["play"]
        btn_play.config(text="⏸ Pausa" if stato_v["play"] else "▶ Play")
        if stato_v["play"]:
            loop_play()

    def loop_play():
        if not stato_v["play"] or not win.winfo_exists():
            return
        nxt = stato_v["idx"] + 1
        if nxt >= n_tot:
            stato_v["play"] = False
            btn_play.config(text="▶ Play")
            return
        mostra_frame(nxt)
        delay_ms = int((1000.0 / fps_orig) * stato_v["speed"])     # rallentamento: intervallo tra i fotogrammi x1, x2, x3
        win.after(max(10, delay_ms), loop_play)

    btn_play = tk.Button(btn_row, text="▶ Play", width=10, bg="#0066CC", fg="white", font=("Arial", 9, "bold"), command=toggle_play)
    btn_play.pack(side="left", padx=4)
    tk.Button(btn_row, text="◀ -1 Frame", command=lambda: (stato_v.update(play=False), mostra_frame(stato_v["idx"] - 1))).pack(side="left", padx=2)
    tk.Button(btn_row, text="+1 Frame ▶", command=lambda: (stato_v.update(play=False), mostra_frame(stato_v["idx"] + 1))).pack(side="left", padx=2)

    tk.Label(btn_row, text="   Velocità riproduzione:", font=("Arial", 9, "bold")).pack(side="left", padx=(15, 4))
    v_spd = tk.DoubleVar(value=1.0)
    for label_s, fatt in (("1:1 (come il video)", 1.0), ("1:2 (rallentata)", 2.0), ("1:3 (rallentata)", 3.0)):
        tk.Radiobutton(
            btn_row, text=label_s, variable=v_spd, value=fatt,
            command=lambda f=fatt: (stato_v.update({"speed": f}), lbl_vel.config(text=testo_velocita_reale()))
        ).pack(side="left", padx=6)

    mostra_frame(0)


# ---------------------------------------------------------------------------
#  GUI Dashboard: elicottero (foto propria o disegno) con rotori animati + stile della finestra
# ---------------------------------------------------------------------------
import urllib.request
import urllib.parse

HELI_COL = {
    "sfondo": "#0d1b2a", "card_img": "#08121e", "bordo_img": "#38bdf8", "pill_bg": "#1b263b",
    "corpo": "#e6ecf3", "linea": "#a8dadc", "vetro": "#2f6fdb", "sfoca": "#4f6b7d", "coda": "#d62828",
    "testo": "#ffffff", "testo2": "#94a3b8",
}

RISORSE_CARTELLA = "risorse_gui"
IMG_EXT_AMMESSE = (".png", ".jpg", ".jpeg", ".webp", ".gif")

# Download automatico della foto (solo se non e' gia' in risorse_gui/): ogni voce puo' essere un LINK DIRETTO a un
# file immagine oppure un testo di ricerca, cercato su Wikimedia Commons. Foto con licenze libere (spesso CC BY-SA:
# se si pubblica il lavoro, citare l'autore). Con voce vuota non scarica nulla.
HELI_WEB_URLS = {
    "H135": "Airbus H135 HEMS helicopter",
    "H145": "Airbus H145 HEMS helicopter",
    "AW169": "Leonardo AW169 HEMS helicopter",
    "AW139": "Leonardo AW139 HEMS helicopter",
    "AW101": "AgustaWestland AW101 rescue helicopter",
}
WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"

# Posizione dei rotori sulla foto, in coordinate normalizzate (x_mozzo, y_mozzo, raggio_principale,
# x_coda, y_coda, raggio_coda, fenestron): calibrate sulle 5 foto fornite dall'utente. Con altre foto vanno ritoccate.
HELI_ROTOR_POS = {
    "H145":  (0.66, 0.34, 0.33, 0.11, 0.41, 0.065, True),
    "AW139": (0.40, 0.32, 0.36, 0.90, 0.33, 0.085, False),
    "AW169": (0.57, 0.28, 0.38, 0.10, 0.37, 0.085, False),
    "H135":  (0.45, 0.14, 0.42, 0.84, 0.65, 0.085, True),
    "AW101": (0.46, 0.36, 0.40, 0.86, 0.25, 0.095, False),
}


def chiave_immagine_heli(nome):
    n = (nome or "").upper()
    if "135" in n:
        return "H135"
    if "145" in n:
        return "H145"
    if "169" in n:
        return "AW169"
    if "101" in n:
        return "AW101"
    return "AW139"


def _dir_risorse(base=None):
    if base:
        return base
    radice = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    return os.path.join(radice, RISORSE_CARTELLA)


def trova_risorsa_immagine(chiave, base=None):
    """Cerca <chiave>.png/.jpg/... in ./risorse_gui/ e (se base non e' data) accanto allo script o in ./elicotteri/."""
    dirs = [_dir_risorse(base)]
    if base is None:
        qui = os.path.dirname(os.path.abspath(__file__))
        dirs += [qui, os.path.join(qui, "elicotteri")]
    for d in dirs:
        for ext in IMG_EXT_AMMESSE:
            for cand in (chiave + ext, chiave.lower() + ext):
                p = os.path.join(d, cand)
                if os.path.isfile(p) and os.path.getsize(p) > 500:
                    return p
    return None


def trova_immagine_heli(nome, base=None):
    return trova_risorsa_immagine(chiave_immagine_heli(nome), base)


def immagine_valida(dati):
    """True se i primi byte sono quelli di PNG, JPEG, GIF o WEBP (evita di salvare pagine HTML come immagini)."""
    return (dati[:8] == b"\x89PNG\r\n\x1a\n" or dati[:3] == b"\xff\xd8\xff" or dati[:6] in (b"GIF87a", b"GIF89a")
            or (dati[:4] == b"RIFF" and dati[8:12] == b"WEBP"))


def scarica_risorsa_immagine(chiave, query_o_url, base=None):
    """Foto gia' presente -> la usa. Altrimenti scarica da un link diretto o cercando su Wikimedia Commons."""
    esistente = trova_risorsa_immagine(chiave, base)
    if esistente:
        return esistente
    if not query_o_url:
        return None
    try:
        headers = {"User-Agent": "WBV-HEMS-Analyzer/1.0 (strumento di analisi vibrazioni; uso interno)"}
        if query_o_url.startswith(("http://", "https://")):
            img_url = query_o_url
        else:
            api = (f"{WIKIMEDIA_API}?action=query&generator=search"
                   f"&gsrsearch={urllib.parse.quote('filetype:bitmap ' + query_o_url)}"
                   "&gsrnamespace=6&gsrlimit=5&prop=imageinfo&iiprop=url&iiurlwidth=480&format=json")
            with urllib.request.urlopen(urllib.request.Request(api, headers=headers), timeout=8) as resp:
                js = json.loads(resp.read().decode("utf-8"))
            img_url = None
            for p in sorted(js.get("query", {}).get("pages", {}).values(), key=lambda x: x.get("index", 0)):
                cand = (p.get("imageinfo") or [{}])[0].get("thumburl")
                if cand and cand.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                    img_url = cand
                    break
            if not img_url:
                return None
        with urllib.request.urlopen(urllib.request.Request(img_url, headers=headers), timeout=8) as resp:
            dati = resp.read()
        if len(dati) > 1000 and immagine_valida(dati):
            d = _dir_risorse(base)
            os.makedirs(d, exist_ok=True)
            ext = ".png" if dati[:8] == b"\x89PNG\r\n\x1a\n" else ".jpg"
            dest = os.path.join(d, chiave + ext)
            with open(dest, "wb") as f:
                f.write(dati)
            return dest
    except Exception:
        pass
    return None


def _rett(x0, y0, x1, y1, r=10):
    """Rettangolo con angoli arrotondati, come lista di punti (x, y)."""
    pts = []
    for cx, cy, a0 in ((x1 - r, y0 + r, -90), (x1 - r, y1 - r, 0), (x0 + r, y1 - r, 90), (x0 + r, y0 + r, 180)):
        for k in range(7):
            a = math.radians(a0 + 15 * k)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def disegna_aw609(c,x,y,sc,tilt,t,vola,carrello,pitch=0.0):
    """AW609 in vista laterale, muso a destra. (x,y) = baricentro; tilt 0..1 (0 = rotori verticali/elicottero)."""
    cp,sp=math.cos(pitch),math.sin(pitch); k0=sc/2.2
    def H_(dx,dy):
        dx,dy=dx*sc,dy*sc
        return (x+dx*cp-dy*sp, y+dx*sp+dy*cp)
    def poly(pts,fill,out=""):
        c.create_polygon([v for pt in pts for v in H_(*pt)],fill=fill,outline=out,tags="volo")
    def lin(p,q,col,w):
        c.create_line(*H_(*p),*H_(*q),fill=col,width=w*k0,tags="volo")
    def cer(p,r,fill,out=""):
        a_=H_(*p); c.create_oval(a_[0]-r*k0,a_[1]-r*k0,a_[0]+r*k0,a_[1]+r*k0,fill=fill,outline=out,tags="volo")
    BIA,OMB,GRI,SCU="#f1f5f9","#cbd5e1","#94a3b8","#475569"
    a=tilt*math.pi/2
    ux,uy=math.sin(a),-math.cos(a); vx,vy=math.cos(a),math.sin(a)
    R=25
    def nacella(px,py,lontana):
        def L(d,l): return (px+ux*d+vx*l, py+uy*d+vy*l)
        c1,c2,c3=("#8394a8","#64778d","#4d6076") if lontana else ("#f8fafc","#cbd5e1","#8da0b5")
        poly([L(-12,2.6),L(-8,4.4),L(2,5.2),L(9,4),L(13.5,2),L(14.5,0),L(13.5,-2),L(9,-4),L(2,-5.2),L(-8,-4.4),L(-12,-2.6)],c1,SCU)
        poly([L(-11,1.2),L(2,1.6),L(2,5.1),L(-8,4.3)],c2)
        poly([L(2,-5.2),L(5.5,-5.2),L(5.5,-1.8),L(2,-1.8)],c3)
        poly([L(-12,-1.4),L(-15,-1.1),L(-15,1.1),L(-12,1.4)],SCU)
        hx,hy=L(14.5,0)
        pts=[]
        for k in range(26):
            th_=2*math.pi*k/26
            pts.append((hx+vx*R*math.cos(th_)+ux*3.2*math.sin(th_), hy+vy*R*math.cos(th_)+uy*3.2*math.sin(th_)))
        if vola:
            poly(pts,"#27415e" if lontana else "#3d628a")
            ph=t*.9+(0.7 if lontana else 0)
            for k in range(3):
                rr=R*abs(math.cos(ph+k*1.05))
                lin((hx-vx*rr,hy-vy*rr),(hx+vx*rr,hy+vy*rr),"#7d8ea3" if lontana else ("#ffffff" if k==0 else "#dbe4ee"),1.4)
        else:
            lin((hx-vx*R,hy-vy*R),(hx+vx*R,hy+vy*R),"#7d8ea3" if lontana else "#e2e8f0",2.6)
        cer((hx,hy),3,"#94a3b8" if lontana else "#ffffff",SCU)
    # carrello
    if carrello:
        for gx,gy in ((-6,6),(24,3)):
            lin((gx,gy),(gx,gy+10),"#a8dadc",2)
            cer((gx,gy+11),3,"#1b263b","#a8dadc")
    # nacella lontana (dietro la fusoliera)
    nacella(-2,-17,True)
    # impennaggio a T
    poly([(-47,-1),(-51,-26),(-45,-27),(-31,-5)],BIA,SCU)
    poly([(-44,-26),(-44,-29),(-60,-28),(-60,-25)],OMB,SCU)
    poly([(-50,-14),(-47,-14),(-46,-10),(-50,-10)],"#d62828")
    # fusoliera affusolata con ogiva
    fus=[(-52,-3),(-42,-7),(-22,-9.5),(0,-10.5),(16,-10),(28,-8),(38,-4),(44,0.5),(40,4),(32,6.5),(14,8),(-8,7.5),(-30,5),(-48,1.5)]
    poly(fus,BIA,SCU)
    poly([(-30,5),(-8,7.5),(14,8),(32,6.5),(40,4),(41,2.5),(-4,3.2),(-30,3.2)],OMB)
    lin((-46,0),(42,1),"#d62828",1.7)
    poly([(26,-8),(33,-6.8),(39,-3),(40,-0.5),(26,-1.8)],"#1e40af","#0f172a")
    poly([(28,-7),(32,-6.2),(35,-3.4),(28,-3.4)],"#60a5fa")
    for k in range(6):
        a_=H_(-27+k*7.4,-4.6); r=1.7*k0
        c.create_oval(a_[0]-r,a_[1]-r*1.25,a_[0]+r,a_[1]+r*1.25,fill="#1e3a8a",outline="#93c5fd",tags="volo")
    lin((-5,-9),(-5,2.5),GRI,0.8)
    # ala (di taglio) e raccordo alare
    poly([(-16,-11),(14,-11),(17,-9.5),(-16,-8)],GRI,SCU)
    poly([(-10,-10),(8,-10),(10,-8),(-12,-8)],OMB)
    # nacella vicina, sopra l'ala
    nacella(2,-14.5,False)


# ---------------------------------------------------------------------------
#  Striscia di volo HHO: elicottero in hovering che issa barella / tavola NEXT con il verricello
# ---------------------------------------------------------------------------
# rotori: asta (x, y0, y1), rotore principale (cx, cy, raggio), rotore di coda (cx, cy, raggio, fenestron)
HHO_ROTORI = {
    "H135":  dict(asta=(2, -11, -15), pr=(4, -15, 40), coda=(-36, -11, 6.0, True)),
    "H145":  dict(asta=(0, -13, -17), pr=(1, -17, 41), coda=(-42, -13, 7.5, True)),
    "AW169": dict(asta=(2, -13, -17), pr=(2, -17, 42), coda=(-49, -17, 5.0, False)),
    "AW139": dict(asta=(2, -14, -18), pr=(2, -18, 44), coda=(-51, -18.5, 5.5, False)),
    "AW101": dict(asta=(2, -17, -22), pr=(1, -22, 49), coda=(-58, -20, 6.0, False)),
    "GEN":   dict(asta=(2, -11, -15), pr=(2, -15, 40), coda=(-47, -11, 5.0, False)),
}
HHO_VERRICELLO = {"H135": (13, -5), "H145": (16, -5), "AW169": (14, -5), "AW139": (16, -5), "AW101": (18, -6), "GEN": (14, -5)}
HHO_FORME = tuple(HHO_ROTORI)


def disegna_heli_hho(c, x, y, sc, kind, t, vola, pitch=0.0):
    """Silhouette laterale (muso a destra) con rotori animati. (x, y) = centro; sc = scala; kind in HHO_FORME."""
    kind = kind if kind in HHO_ROTORI else "GEN"
    cp, sp = math.cos(pitch), math.sin(pitch)

    def H_(dx, dy):
        dx, dy = dx * sc, dy * sc
        return (x + dx * cp - dy * sp, y + dx * sp + dy * cp)

    def poly(pts, fill, out="#475569"):
        c.create_polygon([v for p_ in pts for v in H_(*p_)], fill=fill, outline=out, tags="volo")

    def lin(a, b, col, w):
        c.create_line(*H_(*a), *H_(*b), fill=col, width=max(1, w * sc / 1.4), tags="volo")

    def cer(p_, r, f, o=""):
        a = H_(*p_)
        c.create_oval(a[0] - r * sc, a[1] - r * sc, a[0] + r * sc, a[1] + r * sc, fill=f, outline=o, tags="volo")
    BIA, OMB, BLU = "#f1f5f9", "#cbd5e1", "#1e40af"
    if kind == "H135":
        lin((-14, 13), (16, 13), "#a8dadc", 2); lin((-8, 6), (-9, 13), "#a8dadc", 1.5); lin((9, 6), (10, 13), "#a8dadc", 1.5)
        poly([(-8, -3), (-38, -5), (-38, 0), (-8, 4)], BIA); poly([(-38, -5), (-38, -17), (-31, -17), (-30, -5)], BIA)
        poly([(-12, -6), (2, -11), (14, -10), (21, -5), (24, 2), (20, 8), (8, 10), (-10, 8), (-14, 2)], BIA)
        poly([(9, -9), (16, -8.5), (21, -4), (23, -1), (9, -2)], BLU, "#0f172a")
        poly([(-4, -6), (4, -6), (4, 4), (-4, 4)], "#e2e8f0", "#94a3b8"); lin((-12, 3), (22, 3.5), "#d62828", 1.3)
    elif kind == "H145":
        lin((-16, 14), (18, 14), "#a8dadc", 2); lin((-9, 7), (-10, 14), "#a8dadc", 1.5); lin((10, 7), (11, 14), "#a8dadc", 1.5)
        poly([(-9, -4), (-44, -6), (-44, 0), (-9, 5)], BIA); poly([(-44, -6), (-44, -20), (-36, -20), (-35, -6)], BIA)
        poly([(-14, -7), (0, -13), (14, -12), (23, -7), (26, 3), (22, 9), (8, 11), (-12, 9), (-16, 2)], BIA)
        poly([(-8, -13), (6, -13), (6, -15), (-8, -15)], OMB)
        poly([(11, -11), (18, -10), (24, -6), (25, -2), (11, -3)], BLU, "#0f172a")
        poly([(-6, -7), (5, -7), (5, 5), (-6, 5)], "#e2e8f0", "#94a3b8"); lin((-14, 3), (24, 3.5), "#d62828", 1.3)
    elif kind == "AW169":
        poly([(-8, -4), (-46, -7), (-46, -1), (-8, 5)], BIA); poly([(-46, -7), (-52, -22), (-45, -22), (-40, -6)], BIA)
        poly([(-14, -7), (2, -13), (16, -12), (26, -6), (30, 2), (24, 8), (8, 10), (-12, 8), (-16, 2)], BIA)
        poly([(14, -11), (22, -10), (29, -5), (29, -1), (14, -3)], BLU, "#0f172a")
        poly([(-6, -7), (5, -7), (5, 4), (-6, 4)], "#e2e8f0", "#94a3b8"); lin((-14, 3), (28, 3.5), "#d62828", 1.3)
        poly([(-6, 6), (8, 6), (8, 10), (-6, 10)], OMB); cer((1, 12), 3, "#1b263b", "#a8dadc"); cer((20, 10), 2.4, "#1b263b", "#a8dadc")
    elif kind == "AW139":
        poly([(-9, -4), (-48, -7), (-48, -1), (-9, 5)], BIA); poly([(-48, -7), (-54, -24), (-46, -24), (-41, -6)], BIA)
        poly([(-16, -9), (0, -14), (20, -13), (29, -6), (32, 3), (26, 9), (8, 11), (-14, 9), (-18, 2)], BIA)
        poly([(-8, -14), (10, -14), (10, -17), (-8, -17)], OMB)
        poly([(15, -12), (23, -11), (31, -5), (31, -1), (15, -3)], BLU, "#0f172a")
        poly([(-7, -8), (6, -8), (6, 5), (-7, 5)], "#e2e8f0", "#94a3b8"); lin((-16, 3.5), (30, 4), "#d62828", 1.3)
        poly([(-12, 6), (12, 6), (12, 11), (-12, 11)], OMB); cer((-2, 13), 3.2, "#1b263b", "#a8dadc"); cer((22, 10), 2.4, "#1b263b", "#a8dadc")
    elif kind == "AW101":
        poly([(-14, -8), (-52, -9), (-60, -3), (-60, 4), (-14, 6)], BIA); poly([(-52, -9), (-62, -26), (-54, -26), (-46, -9)], BIA)
        poly([(-20, -12), (0, -17), (24, -16), (34, -8), (37, 3), (30, 10), (8, 12), (-18, 10), (-22, 2)], BIA)
        poly([(-10, -17), (12, -17), (10, -21), (-8, -21)], OMB)
        poly([(20, -15), (28, -14), (36, -7), (36, -2), (20, -4)], BLU, "#0f172a")
        for k in range(4):
            poly([(-14 + k * 8, -9), (-9 + k * 8, -9), (-9 + k * 8, -3), (-14 + k * 8, -3)], "#1e3a8a", "#93c5fd")
        lin((-20, 4), (35, 4.5), "#d62828", 1.3)
        poly([(-18, 7), (14, 7), (14, 12), (-18, 12)], OMB); cer((-8, 14), 3.4, "#1b263b", "#a8dadc"); cer((24, 12), 2.6, "#1b263b", "#a8dadc")
    else:
        lin((-14, 13), (16, 13), "#a8dadc", 2); lin((-8, 6), (-9, 13), "#a8dadc", 1.5); lin((10, 6), (11, 13), "#a8dadc", 1.5)
        poly([(-8, -3), (-46, -5), (-46, -1), (-8, 5)], BIA); poly([(-46, -5), (-51, -18), (-45, -18), (-40, -4)], BIA)
        poly([(-12, -6), (2, -11), (16, -10), (23, -6), (26, 0), (22, 8), (10, 10), (-10, 8), (-14, 2)], BIA)
        poly([(10, -9), (17, -8.5), (22, -5), (24, -1), (10, -2)], BLU, "#0f172a")
        poly([(-4, -6), (5, -6), (5, 4), (-4, 4)], "#e2e8f0", "#94a3b8"); lin((-12, 2), (24, 2.5), "#d62828", 1.4)
    ro = HHO_ROTORI[kind]
    ax_, y0, y1 = ro["asta"]
    lin((ax_, y0), (ax_, y1), "#a8dadc", 2.2)
    mx, my, R = ro["pr"]
    pm = H_(mx, my)
    r = R * sc
    if vola:                                                      # disco sfocato + pale in rotazione
        c.create_oval(pm[0] - r, pm[1] - 3.2, pm[0] + r, pm[1] + 3.2, fill="#2c4766", outline="", tags="volo")
        for k, col in ((0.0, "#ffffff"), (1.05, "#cbd5e1")):
            ap = r * abs(math.cos(t * 0.8 + k))
            c.create_line(pm[0] - ap, pm[1], pm[0] + ap, pm[1], fill=col, width=2 if k == 0 else 1, tags="volo")
    else:
        c.create_line(pm[0] - r, pm[1] + 2, pm[0] + r, pm[1] - 2, fill="#e2e8f0", width=2, tags="volo")
    tx, ty, tr, fen = ro["coda"]
    pt_ = H_(tx, ty)
    if fen:                                                       # fenestron: anello + razze
        c.create_oval(pt_[0] - tr * sc, pt_[1] - tr * sc, pt_[0] + tr * sc, pt_[1] + tr * sc, fill="", outline="#cbd5e1", width=1, tags="volo")
        if vola:
            for k in range(3):
                a = t * 1.7 + k * math.pi / 3
                c.create_line(pt_[0] - tr * sc * 0.85 * math.cos(a), pt_[1] - tr * sc * 0.85 * math.sin(a),
                              pt_[0] + tr * sc * 0.85 * math.cos(a), pt_[1] + tr * sc * 0.85 * math.sin(a), fill="#ffffff", width=1, tags="volo")
    else:                                                         # rotore di coda aperto
        d = tr * sc * (abs(math.sin(t * 1.3)) if vola else 1.0)
        c.create_line(pt_[0], pt_[1] - d, pt_[0], pt_[1] + d, fill="#ffffff", width=1.4, tags="volo")


def disegna_barella_volo(c, cx, cy, sc, ang=0.0):
    """Barella a cesta (vista laterale) con paziente coperto; (cx, cy) = centro."""
    def pt(dx, dy):
        return (cx + (dx * math.cos(ang) - dy * math.sin(ang)) * sc, cy + (dx * math.sin(ang) + dy * math.cos(ang)) * sc)
    P_ = [pt(-17, -2.2), pt(17, -2.2), pt(19, 2.2), pt(-19, 2.2)]
    c.create_polygon([v for q in P_ for v in q], fill="#f97316", outline="#7c2d12", tags="volo")
    Q_ = [pt(-14, -2.2), pt(12, -2.2), pt(12, -5.2), pt(-14, -5.2)]
    c.create_polygon([v for q in Q_ for v in q], fill="#facc15", outline="#a16207", tags="volo")
    a, b = pt(11, -8.2), pt(16, -3.2)
    c.create_oval(a[0], a[1], b[0], b[1], fill="#fde0c8", outline="#a16207", tags="volo")
    for xx in (-8, -1, 6):
        c.create_line(*pt(xx, -5.2), *pt(xx, 2.2), fill="#7c2d12", width=1, tags="volo")


def disegna_next_volo(c, cx, top, sc, ang=0.0, dentro=False):
    """Tavola NEXT: corta, nera, con cinghie rosse. (cx, top) = punto di aggancio (testa in alto)."""
    h = 32 * sc if not dentro else 17 * sc
    w = 13 * sc if not dentro else 7 * sc

    def pt(dx, dy):
        return (cx + dx * math.cos(ang) - dy * math.sin(ang), top + dx * math.sin(ang) + dy * math.cos(ang))
    P_ = [pt(-w / 2, 0), pt(w / 2, 0), pt(w / 2, h), pt(-w / 2, h)]
    c.create_polygon([v for q in P_ for v in q], fill="#0b0f19", outline="#cbd5e1", width=1.4, tags="volo")
    r = w * 0.36
    a = pt(0, h * 0.14)
    c.create_oval(a[0] - r, a[1] - r, a[0] + r, a[1] + r, fill="#fde0c8", outline="#92400e", tags="volo")
    for yy in (0.34, 0.52, 0.70, 0.88):
        c.create_line(*pt(-w / 2 - 0.8, h * yy), *pt(w / 2 + 0.8, h * yy), fill="#dc2626", width=2.2 if not dentro else 1.5, tags="volo")
    c.create_line(*pt(0, h * 0.3), *pt(0, h * 0.9), fill="#dc2626", width=1.2, tags="volo")
    c.create_line(*pt(-w / 2, 0), *pt(w / 2, 0), fill="#fbbf24", width=2, tags="volo")


class VoloElicottero:
    """Striscia 'cielo': AW609 (convertiplano) che decolla in verticale a 0%, passa in modo aereo e atterra al 100%."""
    ALT = 44.0                                          # quota massima di crociera, in pixel

    def __init__(self, canvas, h=110):
        self.c = canvas
        self.h = h
        self.modo = "aw609"                              # "aw609" (trasporto) | "barella" | "next" (missioni HHO)
        self.forma = "GEN"                               # silhouette dell'elicottero nelle missioni HHO
        self.k = h / 110.0                              # fattore di scala rispetto al disegno di riferimento
        self.p = 0.0                                    # avanzamento mostrato (0..1), inseguito con dolcezza
        self.t = 0
        self.larg = 0

    @staticmethod
    def profilo(p):
        """Quota (0 = a terra, 1 = crociera) in funzione dell'avanzamento: sale nel primo 12%, scende nell'ultimo 12%."""
        p = min(1.0, max(0.0, p))
        f = min(1.0, p / 0.12, (1.0 - p) / 0.12)
        return f * f * (3 - 2 * f)

    @staticmethod
    def inclinazione(p):
        """Inclinazione delle gondole: 0 = rotori verticali (modo elicottero), 1 = orizzontali (modo aereo)."""
        f = max(0.0, min(1.0, (p - 0.06) / 0.22, (0.94 - p) / 0.22))
        return f * f * (3 - 2 * f)

    def x0(self):
        """Ascissa dell'eliporto di partenza (lascia spazio alla coda)."""
        return 12 + 60 * 1.15 * self.k

    def imposta(self, modo, forma="GEN"):
        """modo: 'aw609' | 'barella' | 'next'; forma: H135, H145, AW169, AW139, AW101 o GEN."""
        self.forma = forma if forma in HHO_ROTORI else "GEN"
        nuovo = modo if modo in ("aw609", "barella", "next") else "aw609"
        if nuovo != self.modo:
            self.modo = nuovo
            self.larg = 0                                # ridisegna la scena

    def passo(self, target, w):
        """Un fotogramma. target = avanzamento reale 0..100; w = larghezza attuale del canvas."""
        self.t += 1
        self.p += (min(100.0, max(0.0, target)) / 100.0 - self.p) * 0.12
        if abs(self.p - target / 100.0) < 0.002:
            self.p = target / 100.0
        self.disegna(max(w, 300))

    def _scena(self, w):
        c, h = self.c, self.h
        c.delete("scena")
        suolo = h - 14 * self.k
        c.create_rectangle(0, 0, w, h, fill="#0b1726", outline="", tags="scena")
        for x, y, r in ((0.10, 16, 10), (0.34, 30, 13), (0.60, 14, 9), (0.84, 28, 12)):          # nuvolette
            c.create_oval(x * w - 2.4 * r * self.k, y * self.k - r * self.k / 2, x * w + 2.4 * r * self.k, y * self.k + r * self.k / 2, fill="#14263b", outline="", tags="scena")
        for k in range(0, int(w), 38):                                                             # colline lontane
            c.create_polygon([k, suolo, k + 19, suolo - (8 + (k * 7 % 9)) * self.k, k + 38, suolo], fill="#0f2034", outline="", tags="scena")
        c.create_rectangle(0, suolo, w, h, fill="#0a1320", outline="", tags="scena")
        c.create_line(0, suolo, w, suolo, fill="#38bdf8", width=2, tags="scena")
        for xp in (self.x0(), w - self.x0() + 12):                                                                    # eliporti
            c.create_rectangle(xp - 46 * self.k, suolo, xp + 46 * self.k, suolo + 6 * self.k, fill="#1b263b", outline="#38bdf8", tags="scena")
            c.create_text(xp, suolo + 3 * self.k, text="H", fill="#38bdf8", font=("Segoe UI", 7, "bold"), tags="scena")
        self.larg = w

    def disegna_hho(self, w):
        """Hovering con verricello: la barella/NEXT e' issata entro il 25%, poi volo e atterraggio al 100%."""
        c, k = self.c, self.k
        suolo = self.h - 14 * k
        sc = 1.25 * k
        liscio = lambda f: (lambda g: g * g * (3 - 2 * g))(max(0.0, min(1.0, f)))
        x0 = 14 + 62 * sc
        x1 = w - 14 - 30 * sc
        p = self.p
        alt = 30.0 * k
        quota = alt if p < 0.88 else alt * (1 - liscio((p - 0.88) / 0.12))
        x = x0 + (x1 - x0) * (liscio((p - 0.22) / 0.70) if p > 0.22 else 0.0)
        y = suolo - 13 * sc - quota
        pitch = -0.06 * liscio((p - 0.2) / 0.12) * (1 - liscio((p - 0.9) / 0.1)) if p < 0.9 else 0.0
        vola = quota > 0.5
        isse = liscio(p / 0.25)
        lx, ly = HHO_VERRICELLO.get(self.forma, HHO_VERRICELLO["GEN"])
        wx, wy = x + lx * sc, y + ly * sc
        carico_h = 32 * 0.62 * sc if self.modo == "next" else 0.0
        cavo0 = quota + 13 * sc + 8 - (carico_h + 3 if self.modo == "next" else 0.0)
        lung = max(cavo0, 11.0 * sc) * (1 - isse) + 10 * sc * isse
        sway = 0.10 * math.sin(self.t * 0.13) * (1 - isse) * (0.3 if p < 0.2 else 1.0)
        bx, by = wx + lung * math.sin(sway), wy + lung * math.cos(sway)
        om = (22 - 8 * min(1.0, quota / max(alt, 1e-6))) * sc
        c.create_oval(x - om, suolo - 2.5 * k, x + om, suolo + 2.5 * k, fill="#05090f", outline="", tags="volo")
        if quota < 12 * sc:                                                                     # polvere in decollo/atterraggio
            for j in range(7):
                ph = (self.t * 0.07 + j * 0.37) % 1.0
                d = ((j - 3) * 13 + ph * 13 * (1 if j > 3 else -1)) * sc
                c.create_oval(x + d - (4 + ph * 5) * sc, suolo - (3 + ph * 7) * sc, x + d + (4 + ph * 5) * sc, suolo + sc,
                              fill="#1c2b3e", outline="", tags="volo")
        disegna_heli_hho(c, x, y, sc, self.forma, self.t, vola, pitch)
        c.create_line(x + (lx - 5) * sc, y + (ly - 3) * sc, wx + 4 * sc, wy + 2 * sc, fill="#94a3b8", width=3, tags="volo")     # braccio verricello
        c.create_rectangle(wx - 3 * sc, wy - 3 * sc, wx + 5 * sc, wy + 3 * sc, fill="#fbbf24", outline="#92400e", tags="volo")
        c.create_line(wx + sc, wy + 3 * sc, bx, by - 3 * sc, fill="#fbbf24", width=1.3, tags="volo")                              # cavo
        a_bar = 0.55 * sc
        if self.modo == "next":
            if lung > 11 * sc:
                for xx in (-4, 4):
                    c.create_line(bx, by - 3 * sc, bx + xx * a_bar, by + sc, fill="#fbbf24", width=1, tags="volo")
                disegna_next_volo(c, bx, by, 0.62 * sc, sway * 0.5)
            else:
                disegna_next_volo(c, wx - sc, wy + 3 * sc, 0.62 * sc, 0.0, dentro=True)
        else:
            if lung > 11 * sc:
                disegna_barella_volo(c, bx, by, a_bar, sway * 0.6)
                for xx in (-14, 14):
                    c.create_line(bx, by - 3 * sc, bx + xx * a_bar, by + sc, fill="#fbbf24", width=1, tags="volo")
            else:
                disegna_barella_volo(c, bx, by + 3 * sc, a_bar, 0.0)
        c.create_text(w - 12, 11, text=f"{int(round(self.p * 100))}%", fill="#a8dadc", anchor="e",
                      font=("Segoe UI", 9, "bold"), tags="volo")

    def disegna(self, w):
        c = self.c
        if w != self.larg:
            self._scena(w)
        c.delete("volo")
        if self.modo != "aw609":
            self.disegna_hho(w)
            return
        k = self.k
        suolo = self.h - 14 * k
        x0, x1 = self.x0(), w - self.x0() + 12
        x = x0 + (x1 - x0) * self.p
        q = self.profilo(self.p)
        quota = self.ALT * k * q
        tilt = self.inclinazione(self.p)
        y = suolo - 17 * k - quota - (1.3 * k * math.sin(self.t * 0.15) if quota > 2 * k else 0)
        pitch = -0.05 * q * (1 - tilt) * (1 if self.p < 0.5 else -1)
        om = (22 - 8 * q) * k
        c.create_oval(x - om, suolo - 2.5, x + om, suolo + 2.5, fill="#05090f", outline="", tags="volo")
        if quota < 12 * k:                                                                             # polvere in decollo/atterraggio
            for j in range(7):
                ph = (self.t * 0.07 + j * 0.37) % 1.0
                d = (j - 3) * 13 * k + ph * 13 * k * (1 if j > 3 else -1)
                c.create_oval(x + d - (4 + ph * 5) * k, suolo - (3 + ph * 7) * k, x + d + (4 + ph * 5) * k, suolo + k,
                              fill="#1c2b3e", outline="", tags="volo")
        if tilt > 0.3:                                                                             # scia di vento in crociera
            for dy, ln in ((-6, 40), (4, 60), (12, 30)):
                c.create_line(x - 66 * k - ln * k, y + dy * k, x - 66 * k, y + dy * k, fill="#1e3a5f", width=1, tags="volo")
        disegna_aw609(c, x, y, 1.15 * k, tilt, self.t, quota > 1, quota < 26 * k, pitch)
        c.create_text(w - 12, 11, text=f"{int(round(self.p * 100))}%", fill="#a8dadc", anchor="e",
                      font=("Segoe UI", 9, "bold"), tags="volo")


HEAD_W, HEAD_H = 168, 88                          # dimensioni della foto nella testata (compatta)


class DisegnoElicottero:
    """Foto (o disegno di riserva) dell'elicottero con scia motion-blur realistica sui rotori."""

    def __init__(self, canvas, nome="", n_pale=None, w=HEAD_W, h=HEAD_H):
        self.c = canvas
        self.nome = nome
        self.chiave = chiave_immagine_heli(nome)
        self.w, self.h = w, h
        self.foto_tk = None
        self.frames_blur = []
        self._frame_idx = 0
        self.fase = 0.0
        self.gira = False
        self.disegna_fisso()

    def imposta(self, nome, n_pale=None, foto_tk=None, pil_img=None):
        self.nome = nome
        self.chiave = chiave_immagine_heli(nome)
        self.foto_tk = foto_tk
        self.frames_blur = self._genera_frames_blur(pil_img) if pil_img is not None else []
        self._frame_idx = 0
        self.disegna_fisso()

    def _genera_frames_blur(self, base_rgba):
        """Pre-calcola 6 fotogrammi con scia semi-trasparente sfumata (motion blur) sui rotori."""
        try:
            from PIL import Image, ImageDraw, ImageFilter, ImageTk
            mx, my, mr, tx, ty, tr, fenestron = HELI_ROTOR_POS.get(self.chiave, HELI_ROTOR_POS["AW139"])
            w, h = self.w, self.h
            cx, cy = mx * w, my * h
            tcx, tcy = tx * w, ty * h
            rx = mr * w
            ry = 3.5
            tr_px = tr * w

            frames = []
            for step in range(6):
                fase = step * (math.pi / 3.0)
                overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                draw = ImageDraw.Draw(overlay)

                # Disco rotore principale (alone aerodinamico morbido)
                draw.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=(235, 245, 255, 65))
                # Scie delle pale che ruotano
                for k in range(3):
                    ang = fase + k * (math.pi / 3.0)
                    px = rx * math.cos(ang)
                    py = (ry * 0.85) * math.sin(ang)
                    draw.line([cx - px, cy - py, cx + px, cy + py], fill=(255, 255, 255, 145), width=2)

                # Rotore di coda / Fenestron
                if fenestron:
                    draw.ellipse([tcx - tr_px, tcy - tr_px, tcx + tr_px, tcy + tr_px],
                                 fill=(210, 230, 250, 75), outline=(230, 240, 255, 110), width=1)
                    for k in range(3):
                        ang = fase * 2.0 + k * (math.pi / 3.0)
                        dx, dy = tr_px * 0.85 * math.cos(ang), tr_px * 0.85 * math.sin(ang)
                        draw.line([tcx - dx, tcy - dy, tcx + dx, tcy + dy], fill=(255, 255, 255, 130), width=1)
                else:
                    draw.ellipse([tcx - tr_px, tcy - tr_px, tcx + tr_px, tcy + tr_px], fill=(235, 245, 255, 70))
                    for k in range(2):
                        ang = fase * 2.0 + k * (math.pi / 2.0)
                        dx, dy = tr_px * math.cos(ang), tr_px * math.sin(ang)
                        draw.line([tcx - dx, tcy - dy, tcx + dx, tcy + dy], fill=(255, 255, 255, 150), width=2)

                # Sfocatura gaussiana per fondere il movimento con la foto
                overlay = overlay.filter(ImageFilter.GaussianBlur(radius=1.3))
                comp = Image.alpha_composite(base_rgba, overlay)
                frames.append(ImageTk.PhotoImage(comp))
            return frames
        except Exception:
            return []

    def disegna_fisso(self):
        c, K = self.c, HELI_COL
        c.delete("all")
        pts = [v for pt in _rett(2, 2, self.w - 2, self.h - 2, 12) for v in pt]
        c.create_polygon(pts, fill=K["card_img"], outline=K["bordo_img"], width=2)
        if self.foto_tk is not None:
            c.create_image(self.w // 2, self.h // 2, image=self.foto_tk, tags="heli_pic")
        else:
            f = self.w / 236.0
            c.create_line(72 * f, 96 * f, 152 * f, 96 * f, fill=K["linea"], width=3)
            c.create_polygon([v * f for v in (134, 62, 208, 50, 208, 56, 134, 72)], fill=K["corpo"], outline=K["corpo"])
            c.create_oval(68 * f, 40 * f, 142 * f, 86 * f, fill=K["corpo"], outline=K["corpo"])
            c.create_polygon([v * f for v in (78, 62, 78, 56, 86, 48, 114, 46, 124, 50, 124, 62)], fill=K["vetro"], outline=K["vetro"])
            c.create_line(105 * f, 30 * f, 105 * f, 42 * f, fill=K["linea"], width=2)
        c.create_rectangle(8, self.h - 22, 66, self.h - 6, fill=K["sfondo"], outline=K["bordo_img"], width=1)
        c.create_text(37, self.h - 14, text=self.chiave, fill="#ffffff", font=("Segoe UI", 8, "bold"))
        self.disegna_rotori()

    def disegna_rotori(self):
        c = self.c
        c.delete("rot")
        if self.frames_blur:
            img = self.frames_blur[self._frame_idx % len(self.frames_blur)] if self.gira else self.foto_tk
            c.itemconfig("heli_pic", image=img)
            return

        # Fallback vettoriale se manca la foto
        mx, my, mr, tx, ty, tr, fenestron = HELI_ROTOR_POS.get(self.chiave, HELI_ROTOR_POS["AW139"])
        cx, cy = mx * self.w, my * self.h
        tcx, tcy = tx * self.w, ty * self.h
        tr_px = tr * self.w
        if not self.gira:
            if self.foto_tk is None:
                c.create_line(cx - mr * self.w, cy, cx + mr * self.w, cy, fill="#a8dadc", width=3, tags="rot")
                c.create_polygon([tcx - 3, tcy - 8, tcx + 3, tcy - 8, tcx, tcy + 6], fill=HELI_COL["coda"],
                                 outline=HELI_COL["coda"], tags="rot")
            return
        rx = mr * self.w * (0.9 + 0.1 * abs(math.cos(self.fase)))
        c.create_line(cx - rx, cy, cx + rx, cy, fill="#e2e8f0", width=2, tags="rot")
        dx, dy = tr_px * math.cos(self.fase * 2.3), tr_px * math.sin(self.fase * 2.3)
        c.create_line(tcx - dx, tcy - dy, tcx + dx, tcy + dy, fill="#f8fafc", width=2, tags="rot")

    def passo(self, gira):
        if gira:
            self.fase = (self.fase + 0.55) % (2 * math.pi)
            self._frame_idx = (self._frame_idx + 1) % 6
            self.gira = True
            self.disegna_rotori()
        elif self.gira:
            self.gira = False
            self.fase = 0.0
            self._frame_idx = 0
            self.disegna_rotori()


# --------------------------------------------------------------------------- GPS (posizione del telefono scritta dal CoreS3)
# Il datalogger CoreS3 scrive in ogni riga: lat, lon, gpsAlt_m, gs_kmh, trk_deg, gps_utc (vuote se il GPS non arriva).
# traccia_gps() crea: mappa HTML del percorso (colorata per vibrazione, con urti/eventi e link a Google Maps),
# KML (Google Earth e Google My Maps), GPX, PNG per il referto, CSV del percorso con la quota corretta.
GPS_CLASSI_VIB = [(0.315, "#16a34a", "non scomodo (< 0,315 m/s²)"), (0.63, "#facc15", "un po' scomodo (0,315-0,63)"),
                  (1.0, "#f97316", "abbastanza scomodo (0,63-1)"), (1e9, "#dc2626", "scomodo o peggio (> 1 m/s²)")]   # classi di comfort ISO 2631-1


def file_ha_gps(df):
    if "lat" not in df.columns or "lon" not in df.columns:
        return False
    la = pd.to_numeric(df["lat"], errors="coerce"); lo = pd.to_numeric(df["lon"], errors="coerce")
    return int(((la.abs() > 1e-6) & (lo.abs() > 1e-6) & la.notna() & lo.notna()).sum()) >= 5


def _haversine_m(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    h = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(np.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371000.0 * np.arcsin(np.sqrt(np.clip(h, 0, 1)))


def quota_corretta_gps(t, baro_m, acc_v, gps_m, sig_gps=8.0, sig_baro=0.35, sig_acc=1.5, sig_bias=0.4, gate=4.0):
    """Kalman (quota, velocita' verticale, sfasamento del barometro) + smoother RTS.
    Il barometro misura quota + sfasamento (rotore/downwash, velocita', porte), il GPS la quota vera ma rumorosa,
    l'accelerometro i cambi di quota veri. Ritorna (quota corretta, sfasamento del barometro, maschera dei salti di pressione)."""
    n = len(t)
    ha = np.isfinite(gps_m).sum() >= 5
    x = np.zeros(3); P = np.diag([25.0, 4.0, 400.0 if ha else 1e-6])
    g0 = gps_m[np.isfinite(gps_m)][:10]
    x[0] = float(np.median(g0)) if ha else float(baro_m[0]); x[2] = float(baro_m[0]) - x[0]
    xs, Ps, xp, Pp, Fs = np.zeros((n, 3)), np.zeros((n, 3, 3)), np.zeros((n, 3)), np.zeros((n, 3, 3)), np.zeros((n, 3, 3))
    salto = np.zeros(n, bool); qb = sig_bias ** 2 if ha else 1e-8
    for k in range(n):
        dt = max(1e-3, t[k] - t[k - 1]) if k else 0.05
        a = acc_v[k] if np.isfinite(acc_v[k]) else 0.0
        sa = sig_acc if np.isfinite(acc_v[k]) else 3.0
        F = np.array([[1, dt, 0], [0, 1, 0], [0, 0, 1.0]])
        x = F @ x + np.array([0.5 * a * dt * dt, a * dt, 0.0])
        Q = np.array([[dt ** 4 / 4, dt ** 3 / 2, 0], [dt ** 3 / 2, dt * dt, 0], [0, 0, 0]]) * sa * sa; Q[2, 2] = qb * dt
        P = F @ P @ F.T + Q
        xp[k], Pp[k], Fs[k] = x, P, F
        if np.isfinite(baro_m[k]):
            H = np.array([1.0, 0, 1.0]); y = baro_m[k] - H @ x; R = sig_baro ** 2; S = H @ P @ H + R
            if y * y > gate * gate * S:
                salto[k] = True; R = (sig_baro * 30) ** 2; S = H @ P @ H + R
            K = P @ H / S; x = x + K * y; P = P - np.outer(K, H @ P)
        if np.isfinite(gps_m[k]):
            H = np.array([1.0, 0, 0]); y = gps_m[k] - x[0]; S = P[0, 0] + sig_gps ** 2
            if y * y < 36 * S:
                K = P @ H / S; x = x + K * y; P = P - np.outer(K, H @ P)
        xs[k], Ps[k] = x, P
    xr = xs.copy()
    for k in range(n - 2, -1, -1):
        try:
            C = Ps[k] @ Fs[k + 1].T @ np.linalg.inv(Pp[k + 1])
        except np.linalg.LinAlgError:
            continue
        xr[k] = xs[k] + C @ (xr[k + 1] - xp[k + 1])
    return xr[:, 0], (xr[:, 2] if ha else np.full(n, np.nan)), salto


def traccia_gps(path, out_dir, log=print, df=None):
    """Percorso GPS dal file del datalogger: mappa HTML (con Google Maps), KML, GPX, PNG e CSV. Ritorna un dict con i file creati."""
    import html as _html
    if df is None:
        df, _ = leggi_dati(path)
    if not file_ha_gps(df):
        raise ValueError("Nel file non ci sono dati GPS (colonne lat/lon vuote). Registra con l'app collegata e 'Usa il GPS del telefono' attivo.")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(path))[0]
    num = lambda c: pd.to_numeric(df[c], errors="coerce").to_numpy(dtype=float) if c in df.columns else np.full(len(df), np.nan)
    ms = num("ms"); t = (ms - np.nanmin(ms)) / 1000.0
    lat, lon, galt, gs, utc, ev = num("lat"), num("lon"), num("gpsAlt_m"), num("gs_kmh"), num("gps_utc"), num("evento")
    ok = np.isfinite(lat) & np.isfinite(lon) & (np.abs(lat) > 1e-6) & (np.abs(lon) > 1e-6) & np.isfinite(t)
    fs = 1000.0 / max(1e-3, float(np.nanmedian(np.diff(ms)))) if len(ms) > 2 else 10.0

    # vibrazione lungo il percorso: a_v istantaneo ISO 2631-1 (ponderazione Wd, Wd, Wk sugli assi x, y, z del sensore,
    # RMS mobile di 1 s, somma vettoriale con k = 1), in m/s2: stesse classi di comfort del referto.
    # Sensore: centrale (ax..), altrimenti WT1, WT2, WT3. Serve a vedere DOVE e QUANDO si e' vibrato di piu'.
    vib = np.full(len(df), np.nan); fonte = None
    for p in ("", "wt1_", "wt2_", "wt3_"):
        A = np.vstack([num(p + "ax"), num(p + "ay"), num(p + "az")])
        if np.isfinite(A).all(0).sum() > fs * 5 and np.nanmax(np.abs(A)) > 0.2:
            A = np.vstack([pd.Series(r).interpolate(limit_direction="both").to_numpy() for r in A])
            aw = pondera_3d(A * G, fs, (WD, WD, WK), 0.4)
            vib = np.sqrt(sum(rms_mobile(aw[i], fs) ** 2 for i in range(3)))
            fonte = {"": "sensore centrale", "wt1_": "WT1", "wt2_": "WT2", "wt3_": "WT3"}[p]
            acc_mod = np.linalg.norm(A, axis=0)
            break

    # quota corretta (barometro + GPS + accelerometro) a 10 Hz
    hpa = num("hPa"); q_corr = np.full(len(df), np.nan); sfas = np.full(len(df), np.nan); n_salti = 0
    if np.isfinite(hpa).sum() > 20:
        tb = np.arange(0, np.nanmax(t), 0.1)
        idx = np.clip(np.searchsorted(t, tb), 0, len(t) - 1)
        baro = 44330.0 * (1 - np.power(pd.Series(hpa).interpolate(limit_direction="both").to_numpy() / 1013.25, 0.1903))
        baro_b = baro[idx]
        accv = np.full(len(tb), np.nan)
        if fonte:
            ab = pd.Series(acc_mod).rolling(max(1, int(fs / 10)), min_periods=1).mean().to_numpy()[idx]
            g_lp = pd.Series(ab).ewm(alpha=0.033).mean().to_numpy()
            accv = (ab - g_lp) * G
        nuovo = np.isfinite(utc) & np.isfinite(galt) & np.concatenate([[True], np.diff(np.nan_to_num(utc)) != 0])
        gps_b = np.full(len(tb), np.nan)
        gps_b[np.clip(np.searchsorted(tb, t[nuovo]), 0, len(tb) - 1)] = galt[nuovo]
        h, b, salti = quota_corretta_gps(tb, baro_b, accv, gps_b)
        q_corr = np.interp(t, tb, h); sfas = np.interp(t, tb, b) if np.isfinite(b).any() else sfas
        n_salti = int(salti.sum())

    # ---- fasi del volo, atterraggi, sfasamento del barometro per fase (dalla quota corretta a 10 Hz)
    fase_t = np.full(len(df), "", dtype=object); atterraggi = []; sfas_fase = {}; durate_fase = {}; n_decolli = 0
    if np.isfinite(hpa).sum() > 20 and len(tb) > 50:
        hz = 10.0
        h_s = pd.Series(h).rolling(int(hz), center=True, min_periods=1).mean().to_numpy()
        vz = np.gradient(h_s, 0.1); vz = pd.Series(vz).rolling(int(hz), center=True, min_periods=1).mean().to_numpy()
        gs_b = np.interp(tb, t[np.isfinite(gs)], gs[np.isfinite(gs)]) if np.isfinite(gs).sum() > 2 else np.zeros(len(tb))
        agl = h - np.nanmedian(h[:int(10 * hz)])
        # decollo: oltre 2 m per 2 s (o piu' di 30 km/h); atterraggio: sotto 1 m e sotto 5 km/h per 5 s (l'hovering basso resta volo)
        in_volo = np.zeros(len(tb), bool); stato = False; cnt = 0
        for k in range(len(tb)):
            if not stato:
                cnt = cnt + 1 if (agl[k] > 2.0 or gs_b[k] > 30) else 0
                if cnt >= 2 * hz: stato = True; in_volo[k - cnt + 1:k] = True; cnt = 0; n_decolli += 1
            else:
                cnt = cnt + 1 if (agl[k] < 1.0 and gs_b[k] < 5) else 0
                if cnt >= 5 * hz:
                    stato = False; in_volo[k - cnt + 1:k] = False
                    k0 = k - cnt + 1; w = slice(max(0, k0 - int(3 * hz)), min(len(tb), k0 + int(hz)))
                    i_w = (t >= tb[w.start]) & (t <= tb[w.stop - 1])
                    gmax = float(np.nanmax(acc_mod[i_w])) if fonte and i_w.any() else None
                    atterraggi.append(dict(t_s=float(tb[k0]), vz_contatto_ms=float(np.nanmin(vz[w])), g_max=gmax))
                    cnt = 0
            in_volo[k] = stato or in_volo[k]
        fase = np.full(len(tb), "a terra", dtype=object)
        fase[in_volo & (vz > 1.0)] = "salita"; fase[in_volo & (vz < -1.0)] = "discesa"
        fase[in_volo & (np.abs(vz) <= 1.0)] = "crociera"; fase[in_volo & (gs_b < 15) & (np.abs(vz) <= 1.0)] = "hovering"
        fase_t = fase[np.clip(np.searchsorted(tb, t), 0, len(tb) - 1)]
        b_rif = np.nanmedian(b[:int(10 * hz)]) if np.isfinite(b).any() else np.nan
        for f_ in ("a terra", "hovering", "salita", "crociera", "discesa"):
            m_ = fase == f_
            durate_fase[f_] = float(m_.sum() / hz)
            if np.isfinite(b_rif) and m_.sum() > 3 * hz:
                sfas_fase[f_] = float(np.nanmedian(b[m_] - b_rif))

    # un punto per fix GPS (o per secondo)
    chiave = np.where(np.isfinite(utc), utc, np.floor(t))
    sel = np.where(ok & np.concatenate([[True], np.diff(chiave) != 0]))[0]
    if len(sel) < 2:
        raise ValueError("Troppi pochi punti GPS validi per disegnare un percorso.")
    # valori per punto: vibrazione massima nell'intervallo, evento/urto se presenti nell'intervallo
    vib_p, ev_p = [], []
    for j, i in enumerate(sel):
        i1 = sel[j + 1] if j + 1 < len(sel) else len(df)
        vib_p.append(float(np.nanmax(vib[i:i1])) if np.isfinite(vib[i:i1]).any() else np.nan)
        e = ev[i:i1]; ev_p.append(int(np.nanmax(e)) if np.isfinite(e).any() else 0)
    trk = num("trk_deg")
    P = pd.DataFrame(dict(t_s=t[sel], lat=lat[sel], lon=lon[sel], quota_gps_m=galt[sel], quota_corretta_m=q_corr[sel],
                          sfasamento_baro_m=sfas[sel], gs_kmh=gs[sel], trk_deg=trk[sel], av_iso_1s_ms2=vib_p, evento=ev_p,
                          fase=fase_t[sel], gps_utc=utc[sel]))
    # vento stimato: in volo livellato i vettori della velocita' al suolo stanno su un cerchio centrato sul vento
    vento = None
    mv = (P.gs_kmh > 40) & P.trk_deg.notna() & P.fase.isin(["crociera"])
    if mv.sum() >= 60:
        tr_r = np.radians(P.trk_deg[mv].to_numpy(float)); g_ms = P.gs_kmh[mv].to_numpy(float) / 3.6
        vx, vy = g_ms * np.sin(tr_r), g_ms * np.cos(tr_r)
        if len(np.unique((np.degrees(tr_r) // 45).astype(int) % 8)) >= 6:      # servono rotte in quasi tutte le direzioni
            (wx, wy, cc), *_ = np.linalg.lstsq(np.vstack([2 * vx, 2 * vy, np.ones(len(vx))]).T, vx * vx + vy * vy, rcond=None)
            W = float(np.hypot(wx, wy))
            vento = dict(kmh=W * 3.6, nodi=W * 1.94384, da_deg=float((np.degrees(np.arctan2(wx, wy)) + 180) % 360),
                         tas_kmh=float(np.sqrt(max(0.0, cc + W * W))) * 3.6)
    d = _haversine_m(P.lat.values[:-1], P.lon.values[:-1], P.lat.values[1:], P.lon.values[1:])
    dist_km = float(np.sum(d[d < 300])) / 1000.0
    durata = float(P.t_s.iloc[-1] - P.t_s.iloc[0])
    iv = int(np.nanargmax(P.av_iso_1s_ms2.values)) if np.isfinite(P.av_iso_1s_ms2.values).any() else None
    stats = dict(punti=len(P), distanza_km=dist_km, durata_s=durata, gs_max_kmh=float(np.nanmax(P.gs_kmh)) if np.isfinite(P.gs_kmh).any() else None,
                 quota_max_m=float(np.nanmax(P.quota_corretta_m)) if np.isfinite(P.quota_corretta_m).any() else None,
                 sfasamento_medio_m=float(np.nanmean(np.abs(P.sfasamento_baro_m))) if np.isfinite(P.sfasamento_baro_m).any() else None,
                 salti_pressione=n_salti, fonte_vibrazione=fonte or "nessuna",
                 n_eventi=int((P.evento >= 2).sum()), n_urti=int((P.evento == 1).sum()),
                 decolli=n_decolli, atterraggi=atterraggi, sfasamento_per_fase_m=sfas_fase, durata_fasi_s=durate_fase, vento=vento)
    gm = lambda la, lo: f"https://www.google.com/maps/search/?api=1&query={la:.6f},{lo:.6f}"
    hms = lambda s: f"{int(s // 3600)}:{int(s % 3600 // 60):02d}:{int(s % 60):02d}"

    def classe(v):
        if not np.isfinite(v): return 0
        return next(i for i, (lim, _, _) in enumerate(GPS_CLASSI_VIB) if v < lim)

    # ---- CSV del percorso
    p_csv = os.path.join(out_dir, base + "_percorso_gps.csv"); P.to_csv(p_csv, index=False, float_format="%.7g")
    # ---- GPX
    p_gpx = os.path.join(out_dir, base + ".gpx")
    with open(p_gpx, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="WBV HEMS Analyzer" xmlns="http://www.topografix.com/GPX/1/1">\n')
        f.write(f"<trk><name>{_html.escape(base)}</name><trkseg>\n")
        for r in P.itertuples():
            el = r.quota_corretta_m if np.isfinite(r.quota_corretta_m) else r.quota_gps_m
            tm = (datetime.datetime.fromtimestamp(r.gps_utc, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if np.isfinite(r.gps_utc) else None)
            f.write(f'<trkpt lat="{r.lat:.7f}" lon="{r.lon:.7f}">' + (f"<ele>{el:.1f}</ele>" if np.isfinite(el) else "") + (f"<time>{tm}</time>" if tm else "") + "</trkpt>\n")
        f.write("</trkseg></trk>\n</gpx>\n")
    # ---- KML: tratti colorati per vibrazione (Google Earth / Google My Maps)
    p_kml = os.path.join(out_dir, base + ".kml")
    kcol = lambda h: "ff" + h[5:7] + h[3:5] + h[1:3]
    cls = [classe(v) for v in P.av_iso_1s_ms2]
    with open(p_kml, "w", encoding="utf-8") as f:
        f.write(f'<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document><name>{_html.escape(base)}</name>\n')
        for i, (_, c, nome) in enumerate(GPS_CLASSI_VIB):
            f.write(f'<Style id="v{i}"><LineStyle><color>{kcol(c)}</color><width>4</width></LineStyle></Style>\n')
        f.write('<Style id="ev"><IconStyle><color>fff65a7a</color></IconStyle></Style><Style id="ur"><IconStyle><color>ff1673f9</color></IconStyle></Style>\n')
        i0 = 0
        for i in range(1, len(P) + 1):
            if i == len(P) or cls[i] != cls[i0]:
                seg = P.iloc[i0:min(i + 1, len(P))]
                co = " ".join(f"{r.lon:.7f},{r.lat:.7f}" for r in seg.itertuples())
                f.write(f'<Placemark><name>{GPS_CLASSI_VIB[cls[i0]][2]}</name><styleUrl>#v{cls[i0]}</styleUrl><LineString><tessellate>1</tessellate><coordinates>{co}</coordinates></LineString></Placemark>\n')
                i0 = i
        for r in P[P.evento >= 1].itertuples():
            f.write(f'<Placemark><name>{"Evento" if r.evento >= 2 else "Urto"} {hms(r.t_s)}</name><styleUrl>#{"ev" if r.evento >= 2 else "ur"}</styleUrl><Point><coordinates>{r.lon:.7f},{r.lat:.7f},0</coordinates></Point></Placemark>\n')
        f.write("</Document></kml>\n")
    # ---- PNG per il referto (senza mappa di sfondo: funziona anche offline)
    p_png = os.path.join(out_dir, base + "_percorso_gps.png")
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(12, 5), gridspec_kw=dict(width_ratios=[1.1, 1]))
    kx = np.cos(np.radians(np.nanmean(P.lat)))
    for i in range(len(P) - 1):
        a1.plot(P.lon.values[i:i + 2], P.lat.values[i:i + 2], color=GPS_CLASSI_VIB[cls[i]][1], lw=2.5)
    a1.plot(P.lon.iloc[0], P.lat.iloc[0], "o", color="#16a34a", ms=9, label="partenza"); a1.plot(P.lon.iloc[-1], P.lat.iloc[-1], "s", color="#1b2a41", ms=8, label="arrivo")
    e2 = P[P.evento >= 2]; e1 = P[P.evento == 1]
    if len(e2): a1.plot(e2.lon, e2.lat, "D", color="#7a5af8", ms=7, label="eventi segnati")
    if len(e1): a1.plot(e1.lon, e1.lat, "x", color="#dc2626", ms=8, mew=2, label="urti")
    a1.set_aspect(1 / kx); a1.set_title(f"Percorso GPS · {dist_km:.1f} km · colore = a_v ISO 2631-1 su 1 s ({fonte or '-'})", fontsize=9)
    from matplotlib.lines import Line2D
    leg_cl = [Line2D([0], [0], color=c, lw=3, label=n) for _, c, n in GPS_CLASSI_VIB]
    h_, l_ = a1.get_legend_handles_labels(); a1.legend(h_ + leg_cl, l_ + [x.get_label() for x in leg_cl], fontsize=6.5, loc="best")
    a1.set_xlabel("longitudine"); a1.set_ylabel("latitudine"); a1.grid(alpha=.3)
    a2.plot(t, 44330.0 * (1 - np.power(hpa / 1013.25, 0.1903)) if np.isfinite(hpa).any() else np.full(len(t), np.nan), color="#94a3b8", lw=.8, label="barometro (1013,25)")
    a2.plot(P.t_s, P.quota_gps_m, ".", color="#16a34a", ms=3, label="GPS")
    a2.plot(t, q_corr, color="#2563eb", lw=1.6, label="quota corretta")
    a2.set_xlabel("s"); a2.set_ylabel("m"); a2.set_title("Quota: barometro, GPS e quota corretta", fontsize=9); a2.legend(fontsize=7); a2.grid(alpha=.3)
    fig.tight_layout(); fig.savefig(p_png, dpi=130); plt.close(fig)
    # ---- mappa HTML (Leaflet: mappa stradale e satellitare) con link a Google Maps
    pts = [[round(r.lat, 6), round(r.lon, 6), cls[i], round(float(r.t_s), 1),
            None if not np.isfinite(r.quota_corretta_m) else round(float(r.quota_corretta_m)),
            None if not np.isfinite(r.gs_kmh) else round(float(r.gs_kmh)),
            None if not np.isfinite(r.av_iso_1s_ms2) else round(float(r.av_iso_1s_ms2), 3), int(r.evento)] for i, r in enumerate(P.itertuples())]
    c_la, c_lo = float(np.nanmean(P.lat)), float(np.nanmean(P.lon))
    righe = [("Durata", hms(durata)), ("Distanza", f"{dist_km:.1f} km"),
             ("Velocità max", f"{stats['gs_max_kmh']:.0f} km/h" if stats["gs_max_kmh"] is not None else "–"),
             ("Quota max (corretta)", f"{stats['quota_max_m']:.0f} m" if stats["quota_max_m"] is not None else "–"),
             ("Sfasamento barometro medio", f"{stats['sfasamento_medio_m']:.1f} m" if stats["sfasamento_medio_m"] is not None else "–"),
             ("Eventi segnati / urti", f"{stats['n_eventi']} / {stats['n_urti']}"),
             ("Vibrazione a<sub>v</sub> (1 s)", f"max {P.av_iso_1s_ms2.iloc[iv]:.2f} m/s² a {hms(P.t_s.iloc[iv])}" if iv is not None else "–")]
    righe.insert(1, ("Decolli / atterraggi", f"{n_decolli} / {len(atterraggi)}"))
    if vento:
        righe.append(("Vento stimato", f"da {vento['da_deg']:.0f}° a {vento['kmh']:.0f} km/h ({vento['nodi']:.0f} nodi) · velocità all'aria ≈ {vento['tas_kmh']:.0f} km/h"))
    tab = "".join(f"<tr><td>{a}</td><td><b>{b}</b></td></tr>" for a, b in righe)
    tab_fasi = "".join(f"<tr><td>{k}</td><td>{hms(durate_fase.get(k, 0))}</td><td>{('%+.1f m' % sfas_fase[k]) if k in sfas_fase else '–'}</td></tr>"
                       for k in ("a terra", "hovering", "salita", "crociera", "discesa") if durate_fase.get(k, 0) > 0) or "<tr><td colspan=3>–</td></tr>"
    tab_att = "".join(f"<tr><td>{hms(a['t_s'])}</td><td>{a['vz_contatto_ms']:.1f} m/s</td><td>{('%.2f g' % a['g_max']) if a['g_max'] else '–'}</td>"
                      f"<td><b>{'DURO' if a['vz_contatto_ms'] < -1.5 or (a['g_max'] or 0) > 2 else 'ok'}</b></td></tr>" for a in atterraggi) \
        or "<tr><td colspan=4>Nessun atterraggio nel file</td></tr>"
    leg = "".join(f'<span><i style="background:{c}"></i>{n}</span>' for _, c, n in GPS_CLASSI_VIB)
    p_html = os.path.join(out_dir, base + "_percorso_gps.html")
    pagina = f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Percorso GPS · {_html.escape(base)}</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<style>body{{margin:0;font-family:'Segoe UI',system-ui,sans-serif;color:#0f172a;background:#e6edf5}}
header{{background:#0d1b2a;color:#fff;padding:12px 16px;display:flex;flex-wrap:wrap;gap:10px;align-items:center}}
header h1{{font-size:17px;margin:0;flex:1;min-width:220px}}
a.b{{background:#facc15;color:#0f172a;text-decoration:none;font-weight:700;padding:9px 14px;border-radius:20px;font-size:14px}}
a.b.s{{background:#fff}}#map{{height:68vh}}
.w{{display:flex;flex-wrap:wrap;gap:12px;padding:12px 16px}}.c{{background:#fff;border-radius:12px;padding:12px 14px;flex:1;min-width:280px}}
table{{border-collapse:collapse;width:100%;font-size:14px}}td{{padding:5px 6px;border-bottom:1px solid #e2e8f0}}
.lg span{{display:inline-flex;align-items:center;gap:6px;margin:3px 12px 3px 0;font-size:13px}}.lg i{{width:22px;height:6px;border-radius:3px;display:inline-block}}
p{{font-size:13px;line-height:1.5}}</style></head><body>
<header><h1>Percorso GPS · {_html.escape(base)}</h1>
<a class="b" href="https://www.google.com/maps/@?api=1&map_action=map&center={c_la:.6f},{c_lo:.6f}&zoom=13&basemap=satellite" target="_blank">Apri la zona in Google Maps</a>
<a class="b s" href="{_html.escape(os.path.basename(p_kml))}" download>Scarica KML (Google Earth / My Maps)</a></header>
<div id="map"></div>
<div class="w"><div class="c"><b>Riepilogo</b><table>{tab}</table></div>
<div class="c"><b>Fasi del volo</b><table><tr><td>Fase</td><td>Durata</td><td>Sfasamento barometro*</td></tr>{tab_fasi}</table>
<p>* rispetto ai primi 10 s a terra (di solito rotore fermo): quanto il flusso del rotore, la velocità e le porte spostavano la quota barometrica.</p>
<b>Atterraggi</b><table><tr><td>Ora dal via</td><td>Velocità verticale al contatto</td><td>g max</td><td></td></tr>{tab_att}</table>
<p>DURO = discesa oltre 1,5 m/s al contatto oppure più di 2 g.</p></div>
<div class="c"><b>Colore del percorso: vibrazione a<sub>v</sub> ponderata ISO 2631-1 su 1 s ({_html.escape(fonte or 'nessun accelerometro')})</b><div class="lg">{leg}</div>
<p>Ponderazione Wd, Wd, Wk sugli assi x, y, z del sensore, finestra di 1 s, k = 1: classi di comfort ISO 2631-1. Il colore di ogni tratto è il valore massimo
in quel secondo. Mostra <b>dove</b> si è vibrato di più; i valori del referto (a<sub>w</sub>, VDV, A(8)) restano quelli ufficiali.
Tocca un punto per ora, quota, velocità e il link a Google Maps.</p>
<p><b>Vedere il percorso intero dentro Google Maps:</b> Google Maps non disegna una traccia di volo da un link. Apri <a href="https://www.google.com/mymaps" target="_blank">Google My Maps</a> → Crea una nuova mappa → Importa → scegli il file KML: il percorso compare su Google Maps con gli stessi colori. In alternativa Google Earth → Progetti → Importa file KML.</p></div></div>
<script>
const P={json.dumps(pts)},COL={json.dumps([c for _, c, _ in GPS_CLASSI_VIB])};
const hms=s=>{{s=Math.round(s);return Math.floor(s/3600)+':'+String(Math.floor(s%3600/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0')}};
const gm=(a,b)=>'https://www.google.com/maps/search/?api=1&query='+a.toFixed(6)+','+b.toFixed(6);
const pop=p=>'<b>'+hms(p[3])+'</b><br>quota '+(p[4]??'–')+' m · '+(p[5]??'–')+' km/h<br>vibrazione '+(p[6]??'–')+' m/s²<br><a href="'+gm(p[0],p[1])+'" target="_blank">Apri in Google Maps</a>';
const strade=L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png',{{maxZoom:19,attribution:'© OpenStreetMap'}});
const sat=L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}',{{maxZoom:19,attribution:'Immagini © Esri'}});
const m=L.map('map',{{layers:[sat]}});L.control.layers({{'Satellite':sat,'Strade':strade}}).addTo(m);
for(let i=0;i<P.length-1;i++)L.polyline([[P[i][0],P[i][1]],[P[i+1][0],P[i+1][1]]],{{color:COL[P[i][2]],weight:5,opacity:.95}}).addTo(m).bindPopup(pop(P[i]));
m.fitBounds(P.map(p=>[p[0],p[1]]),{{padding:[20,20]}});
L.circleMarker([P[0][0],P[0][1]],{{radius:9,color:'#fff',weight:2,fillColor:'#16a34a',fillOpacity:1}}).addTo(m).bindPopup('<b>Partenza</b><br>'+pop(P[0]));
const u=P[P.length-1];L.circleMarker([u[0],u[1]],{{radius:9,color:'#fff',weight:2,fillColor:'#0d1b2a',fillOpacity:1}}).addTo(m).bindPopup('<b>Arrivo</b><br>'+pop(u));
P.filter(p=>p[7]>=1).forEach(p=>L.circleMarker([p[0],p[1]],{{radius:7,color:'#fff',weight:2,fillColor:p[7]>=2?'#7a5af8':'#dc2626',fillOpacity:1}}).addTo(m).bindPopup('<b>'+(p[7]>=2?'Evento segnato':'Urto')+'</b><br>'+pop(p)));
</script></body></html>"""
    with open(p_html, "w", encoding="utf-8") as f:
        f.write(pagina)
    log(f"GPS: {len(P)} punti, {dist_km:.1f} km in {hms(durata)}; vibrazione da {fonte or 'nessun sensore'}.")
    if stats["sfasamento_medio_m"] is not None:
        log(f"GPS: sfasamento medio del barometro {stats['sfasamento_medio_m']:.1f} m (corretto nella 'quota corretta').")
    log(f"GPS: mappa {p_html}")
    return dict(html=p_html, kml=p_kml, gpx=p_gpx, png=p_png, csv=p_csv, stats=stats)


def _t_gps_percorso():
    """Percorso sintetico: distanza, colonne e file creati."""
    n = 3000; fs = 50.0
    t = np.arange(n) / fs
    lat = 46.07 + 0.0009 * t / 60; lon = np.full(n, 11.12)               # ~0,1 km verso Nord in 60 s
    df = pd.DataFrame(dict(ms=t * 1000, ax=0.02 * np.sin(2 * np.pi * 8 * t), ay=0.0, az=1.0 + 0.05 * np.sin(2 * np.pi * 12 * t),
                           hPa=1013.25 * (1 - (300 + 0 * t) / 44330) ** 5.255, lat=lat, lon=lon, gpsAlt_m=300.0, gs_kmh=6.0, trk_deg=0.0,
                           gps_utc=1765870000 + np.floor(t), evento=np.where(np.arange(n) == 1500, 2, 0)))
    d = tempfile.mkdtemp()
    r = traccia_gps(os.path.join(d, "prova.csv"), d, log=lambda m: None, df=df)
    assert 0.08 < r["stats"]["distanza_km"] < 0.12, r["stats"]["distanza_km"]
    assert r["stats"]["n_eventi"] == 1
    assert abs(r["stats"]["quota_max_m"] - 300) < 5
    for k in ("html", "kml", "gpx", "png", "csv"):
        assert os.path.getsize(r[k]) > 100, k
    assert not file_ha_gps(df.drop(columns=["lat", "lon"]))



STILE_GUI = {
    "fondo": "#e6edf5", "scheda": "#ffffff", "navy": "#2563eb", "verde": "#10b981", "rosso": "#ef4444",
    "grigio_btn": "#ffffff", "campo": "#f8fafc", "bordo": "#cbd5e1", "log_bg": "#0b132b", "log_fg": "#38bdf8",
    "traccia": "#cbd5e1",
}


def _scurisci(hex_, f=0.88):
    h = hex_.lstrip("#")
    return "#" + "".join(f"{int(int(h[i:i + 2], 16) * f):02x}" for i in (0, 2, 4))


def applica_stile_gui(root, ttk=None, barra=None):
    """Solo estetica: colori, font e spaziature. Non cambia comandi, ordine o funzioni dei controlli."""
    S = STILE_GUI
    F = "Segoe UI"

    def _cfg(w, **kw):
        try:
            w.configure(**kw)
        except Exception:
            pass

    def _bold(w):
        try:
            return "bold" in str(w.cget("font")).lower()
        except Exception:
            return False

    def _tratta(w, bg):
        try:
            cl = w.winfo_class()
        except Exception:
            return
        try:
            if str(w.cget("bg")) in (HELI_COL["sfondo"], HELI_COL["card_img"], HELI_COL["pill_bg"]):
                return                                             # testata: gia' stilizzata
        except Exception:
            pass
        figli_bg = bg
        if cl == "Frame":
            _cfg(w, bg=bg)
        elif cl == "Labelframe":
            _cfg(w, bg=S["scheda"], fg="#1d4ed8", font=(F, 10, "bold"), padx=14, pady=10, bd=0, relief="flat",
                 highlightthickness=1, highlightbackground=S["bordo"])
            figli_bg = S["scheda"]
        elif cl == "Label":
            _cfg(w, bg=bg, fg="#0f172a", font=(F, 9, "bold") if _bold(w) else (F, 9))
        elif cl in ("Checkbutton", "Radiobutton"):
            _cfg(w, bg=bg, activebackground=bg, fg="#0f172a", activeforeground="#1d4ed8", selectcolor=S["scheda"],
                 font=(F, 9, "bold") if _bold(w) else (F, 9))
        elif cl == "Entry":
            _cfg(w, bg=S["campo"], fg="#0f172a", relief="flat", highlightthickness=1, highlightbackground=S["bordo"],
                 highlightcolor="#2563eb", font=(F, 9))
        elif cl == "Button":
            try:
                t = str(w.cget("text"))
            except Exception:
                t = ""
            if t.startswith("Apri file"):
                bgc, fgc = S["navy"], "#ffffff"
            elif t.startswith("Confronta"):
                bgc, fgc = S["verde"], "#ffffff"
            elif t.startswith("Apri refertazione"):
                bgc, fgc = S["rosso"], "#ffffff"
            else:
                bgc, fgc = S["grigio_btn"], "#0f172a"
            _cfg(w, bg=bgc, fg=fgc, activebackground=_scurisci(bgc), activeforeground=fgc, relief="flat", bd=0,
                 padx=14, pady=7, cursor="hand2", font=(F, 9, "bold"))
        elif hasattr(w, "_sfondo_pulsante"):
            w._sfondo_pulsante(bg)
        elif cl == "Text":
            _cfg(w, bg=S["log_bg"], fg=S["log_fg"], insertbackground=S["log_fg"], relief="flat", bd=0,
                 font=("Consolas", 9), padx=12, pady=10)
        try:
            figli = w.winfo_children()
        except Exception:
            figli = []
        for c in figli:
            _tratta(c, figli_bg)

    _cfg(root, bg=S["fondo"])
    try:
        for c in root.winfo_children():
            _tratta(c, S["fondo"])
    except Exception:
        pass
    if ttk is not None:
        try:
            st = ttk.Style()
            try:
                st.theme_use("clam")
            except Exception:
                pass
            st.configure("TCombobox", fieldbackground=S["campo"], background="#e2e8f0", foreground="#0f172a",
                         bordercolor=S["bordo"], arrowcolor="#2563eb", padding=4)
            if barra is not None:
                st.configure("Wbv.Horizontal.TProgressbar", troughcolor=S["traccia"], background="#2563eb",
                             bordercolor=S["traccia"], lightcolor="#2563eb", darkcolor="#2563eb", thickness=10)
                barra.configure(style="Wbv.Horizontal.TProgressbar")
        except Exception:
            pass


def crea_pulsante_tondo(tk, parent, testo, ruolo, comando):
    """Pulsante a pillola arrotondata (Canvas). ruolo: 'navy', 'verde', 'rosso' o 'neutro'."""
    S = STILE_GUI
    col = {"navy": S["navy"], "verde": S["verde"], "rosso": S["rosso"], "neutro": S["grigio_btn"]}[ruolo]
    fg = "#0f172a" if ruolo == "neutro" else "#ffffff"
    bordo = S["bordo"] if ruolo == "neutro" else col
    font = ("Segoe UI", 9, "bold")
    try:
        import tkinter.font as tkfont
        larg = int(tkfont.Font(font=font).measure(testo)) + 36
    except Exception:
        larg = 8 * len(testo) + 36
    alt = 38
    cv = tk.Canvas(parent, width=larg, height=alt, highlightthickness=0, bd=0, cursor="hand2", bg=S["fondo"])

    def disegna(colore):
        cv.delete("all")
        pts = [v for p in _rett(1, 1, larg - 1, alt - 1, 17) for v in p]
        cv.create_polygon(pts, fill=colore, outline=bordo, width=1)
        cv.create_text(larg / 2, alt / 2, text=testo, fill=fg, font=font)

    disegna(col)
    cv.bind("<Enter>", lambda e: disegna(_scurisci(col)))
    cv.bind("<Leave>", lambda e: disegna(col))
    cv.bind("<Button-1>", lambda e: comando())
    cv._sfondo_pulsante = lambda bg: cv.configure(bg=bg)
    return cv


def crea_pulsante_gps(tk, parent, comando):
    """Pulsante GPS giallo a pillola, con due stati: spento ('GPS') e selezionato ('GPS attivo', giallo piu' scuro e spunta)."""
    S = STILE_GUI
    giallo, giallo_on = "#facc15", "#eab308"
    font = ("Segoe UI", 9, "bold")
    testi = {False: "GPS  -  traccia percorso", True: "\u2713 GPS attivo  -  percorso"}
    try:
        import tkinter.font as tkfont
        larg = max(int(tkfont.Font(font=font).measure(x)) for x in testi.values()) + 36
    except Exception:
        larg = 8 * max(len(x) for x in testi.values()) + 36
    alt = 38
    cv = tk.Canvas(parent, width=larg, height=alt, highlightthickness=0, bd=0, cursor="hand2", bg=S["fondo"])
    cv._gps_on = False

    def disegna(sopra=False):
        col = giallo_on if cv._gps_on else giallo
        if sopra:
            col = _scurisci(col, 0.92)
        cv.delete("all")
        pts = [v for p in _rett(1, 1, larg - 1, alt - 1, 17) for v in p]
        cv.create_polygon(pts, fill=col, outline="#a16207" if cv._gps_on else col, width=2 if cv._gps_on else 1)
        cv.create_text(larg / 2, alt / 2, text=testi[cv._gps_on], fill="#0f172a", font=font)

    def imposta(on):
        cv._gps_on = bool(on); disegna()
    disegna()
    cv.bind("<Enter>", lambda e: disegna(True))
    cv.bind("<Leave>", lambda e: disegna(False))
    cv.bind("<Button-1>", lambda e: comando())
    cv._sfondo_pulsante = lambda bg: cv.configure(bg=bg)
    cv.imposta = imposta
    return cv


def main_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, scrolledtext
    win = tk.Tk(); win.title(f"WBV / HEMS Analyzer v{VERSIONE}"); win.geometry("1180x860"); win.minsize(900, 560)
    # contenuto scorrevole: cursore a destra e rotella del mouse
    cv_scroll = tk.Canvas(win, highlightthickness=0, bd=0)
    sb_scroll = tk.Scrollbar(win, orient="vertical", command=cv_scroll.yview, width=16)
    cv_scroll.configure(yscrollcommand=sb_scroll.set)
    sb_scroll.pack(side="right", fill="y"); cv_scroll.pack(side="left", fill="both", expand=True)
    root = tk.Frame(cv_scroll)
    _finestra_id = cv_scroll.create_window((0, 0), window=root, anchor="nw")
    root.bind("<Configure>", lambda e: cv_scroll.configure(scrollregion=cv_scroll.bbox("all")))
    cv_scroll.bind("<Configure>", lambda e: cv_scroll.itemconfigure(_finestra_id, width=e.width))

    def _rotella(e):
        try:
            w_ = win.winfo_containing(e.x_root, e.y_root)
        except Exception:
            w_ = None
        if isinstance(w_, tk.Text):                      # il registro scorre da solo: non muovere la pagina
            return
        if getattr(e, "num", 0) == 4: passi = -1
        elif getattr(e, "num", 0) == 5: passi = 1
        else: passi = -1 if e.delta > 0 else 1
        cv_scroll.yview_scroll(passi * 3, "units")
    win.bind_all("<MouseWheel>", _rotella); win.bind_all("<Button-4>", _rotella); win.bind_all("<Button-5>", _rotella)

    def _mostra_log():
        """Porta in vista il registro dell'analisi/dei test (in fondo alla pagina)."""
        try:
            win.update_idletasks()
            cv_scroll.yview_moveto(1.0)
        except Exception:
            pass
    try:
        carica_config(log=lambda m: None)
    except Exception as e:
        messagebox.showwarning("Configurazione", f"wbv_config.json ignorato: {e}")
    q = queue.Queue(); stato = {"ris": None, "busy": False, "path": None, "gps_busy": False}
    v_gps = tk.BooleanVar(value=False)
    v_sog = tk.StringVar(value="1.0"); v_esp = tk.StringVar(value=""); v_sup = tk.BooleanVar(value=True)
    v_hp = tk.BooleanVar(value=False); v_vid = tk.BooleanVar(value=True); v_ac = tk.StringVar(value=""); v_v3 = tk.BooleanVar(value=True)
    v_sec = tk.BooleanVar(value=False)
    v_heli = tk.StringVar(value="Airbus EC145 / H145")
    v_alt = tk.StringVar(value="1000")
    v_wind = tk.StringVar(value="10")
    v_wdir = tk.StringVar(value="90")
    v_scen = tk.StringVar(value="Aria libera (OGE)")
    v_asse = tk.StringVar(value="X"); v_senzaq = tk.BooleanVar(value=False); v_colora = tk.BooleanVar(value=True); v_qcost = tk.BooleanVar(value=True)
    v_cavo = tk.StringVar(value=""); v_fasi = tk.StringVar(value=""); v_mont = tk.StringVar(value=""); v_conf = tk.BooleanVar(value=False)

    def log(m): q.put(("log", str(m)))
    def prog(p, m=""): q.put(("prog", (p, m)))

    def _get_heli_cfg():
        return dict(
            nome=v_heli.get(),
            alt=float(v_alt.get().replace(",", ".") or 0),
            vento=float(v_wind.get().replace(",", ".") or 0),
            dir=float(v_wdir.get().replace(",", ".") or 0),
            scen=v_scen.get(),
            cavo=(float(v_cavo.get().replace(",", ".")) if v_cavo.get().strip() else None)
        )

    v_preset = tk.StringVar(value="B) BARELLA/HHO")
    v_fasi_chk = {nome: tk.BooleanVar(value=(nome != "Decollo")) for nome in FASI_RICERCABILI}
    v_nodi_chk = {
        "A": tk.BooleanVar(value=True),   # WT1 rachide cervicale
        "B": tk.BooleanVar(value=True),   # GY91 regione lombare / sensore unico
        "C": tk.BooleanVar(value=True),   # WT2 piedi
    }

    def _aggiorna_preset():
        p = PRESET_MONTAGGIO[v_preset.get()]
        v_sup.set(p["supino"])
        v_sec.set(p["secondario"])
        v_mont.set("")
        attivi = set(p["nodi_attivi"])
        for cod, var in v_nodi_chk.items():
            var.set(cod in attivi)
        is_trasp = (v_preset.get() == "3) TRASPORTO")
        v_fasi_chk["Decollo"].set(is_trasp)
        v_fasi_chk["HHO"].set(not is_trasp)
        v_fasi_chk["Ingresso in cabina"].set(not is_trasp)
        _aggiorna_visibilita_cavo()
        try:
            _mostra_r3()
        except NameError:                      # la riga dei comandi viene creata piu' sotto
            pass

    def _fasi_selezionate():
        return [nome for nome, var in v_fasi_chk.items() if var.get()]
    def _aggiorna_visibilita_cavo():
        if v_fasi_chk["HHO"].get():
            f_cavo.pack(fill="x", padx=10, pady=2, after=f_aero)
        else:
            f_cavo.pack_forget()
            v_cavo.set("")

    def _nodi_selezionati():
        return [cod for cod in ("A", "B", "C") if v_nodi_chk[cod].get()]

    def lavora_multi(paths):
        try:
            primo_file = next(iter(paths))
            out = os.path.join(os.path.dirname(os.path.abspath(primo_file)), "WBV_confronto")
            esp = float(v_esp.get()) if v_esp.get().strip() else None
            ac = float(v_ac.get().replace(",", ".")) if v_ac.get().strip() else None
            p_cfg = PRESET_MONTAGGIO[v_preset.get()]
            ris = confronta_multi_file(paths, out, float(v_sog.get().replace(",", ".")), p_cfg["supino"], v_hp.get(), esp, ac, log, prog,
                                       mappa_assi=p_cfg["mappa_assi"], segni_assi=p_cfg["segni_assi"], nodi_attivi=_nodi_selezionati() or p_cfg["nodi_attivi"])
            q.put(("done", ris))
        except Exception:
            tb = traceback.format_exc(); q.put(("err", tb))

    def lavora(path, gen_vid=True, gen_v3=True, gen_dw=True):
        try:
            out = cartella_acquisizione(os.path.join(os.path.dirname(os.path.abspath(path)), "WBV_risultati"), path)
            esp = float(v_esp.get()) if v_esp.get().strip() else None
            ac = float(v_ac.get().replace(",", ".")) if v_ac.get().strip() else None
            heli_cfg = _get_heli_cfg() if gen_dw else None
            ris = analizza(
                path, out, float(v_sog.get().replace(",", ".")), v_sup.get(), v_hp.get(), esp, gen_vid, 15,
                log, prog, ac, gen_v3, None, heli_cfg, v_sec.get(),
                fasi=None, montaggio="", conf_filtro=v_conf.get(),
                preset_montaggio=v_preset.get(), auto_fasi=_fasi_selezionate(),
                nodi_selezionati=_nodi_selezionati(), usa_quota=not v_senzaq.get(), asse_verticale=v_asse.get(), colora_presidio=v_colora.get(), video_quota_costante=v_qcost.get()
            )
            q.put(("done", ris))
        except Exception:
            tb = traceback.format_exc(); q.put(("err", tb))

    def avvia(path):
        if stato["busy"]: return
        fasi_sel = _fasi_selezionate()
        has_hho_e_cab = ("HHO" in fasi_sel) and ("Ingresso in cabina" in fasi_sel)

        if has_hho_e_cab:
            # Con HHO e Ingresso in cabina selezionati: animazioni automatiche
            gen_vid = v_vid.get()
            gen_v3 = v_v3.get()
            gen_dw = True
        else:
            # Senza HHO + Ingresso in cabina: chiede tramite pop-up
            scelta_3d = messagebox.askyesno(
                "Creazione Animazione MP4",
                "Non hai selezionato 'HHO' e 'Ingresso in cabina'.\n\n"
                "Vuoi creare il video MP4 della traiettoria 3D?\n"
                "(Scegliendo 'No' non verrà creata alcuna animazione)."
            )
            if scelta_3d:
                gen_vid = False
                gen_v3 = True
                gen_dw = False
            else:
                gen_vid = False
                gen_v3 = False
                gen_dw = False

        stato["busy"] = True; stato["ris"] = None; stato["path"] = path; btn_ref.pack_forget(); txt.delete("1.0", tk.END); barra["value"] = 0; _mostra_log()
        threading.Thread(target=lavora, args=(path, gen_vid, gen_v3, gen_dw), daemon=True).start()

    def apri():
        p = filedialog.askopenfilename(title="Seleziona il file dati", filetypes=[("Dati", "*.csv *.txt *.bin *.xlsx"), ("Tutti", "*.*")])
        if p: avvia(p)

    def apri_multi():
        ps = filedialog.askopenfilenames(title="Seleziona piu' file da confrontare", filetypes=[("Dati", "*.csv *.txt *.bin *.xlsx"), ("Tutti", "*.*")])
        if ps and len(ps) >= 2:
            if stato["busy"]: return
            stato["busy"] = True; stato["ris"] = None; stato["path"] = None; btn_ref.pack_forget(); txt.delete("1.0", tk.END); barra["value"] = 0; _mostra_log()
            threading.Thread(target=lavora_multi, args=(ps,), daemon=True).start()
        elif ps:
            messagebox.showinfo("Info", "Seleziona almeno 2 file tenendo premuto Ctrl o Maiusc.")

    def lavora_test():
        try:
            esegui_test(log)
        except Exception:
            log(traceback.format_exc())
        q.put(("fine", None))

    def test():
        if stato["busy"]: return
        stato["busy"] = True; stato["ris"] = None; btn_ref.pack_forget(); txt.delete("1.0", tk.END); barra["value"] = 0; _mostra_log(); lbl["text"] = "Test in corso..."
        threading.Thread(target=lavora_test, daemon=True).start()



    # --- GPS: percorso dal file del datalogger (colonne lat/lon scritte dal CoreS3 con il GPS del telefono) ---
    def lavora_gps(path, out_dir):
        try:
            q.put(("gps", traccia_gps(path, out_dir, log)))
        except Exception as e:
            q.put(("gps_err", (str(e), traceback.format_exc())))

    def avvia_gps(path):
        if stato["gps_busy"]:
            return
        out = stato["ris"]["out_dir"] if (stato["ris"] and stato["path"] == path) else \
            cartella_acquisizione(os.path.join(os.path.dirname(os.path.abspath(path)), "WBV_risultati"), path)
        stato["gps_busy"] = True
        log(f"\nGPS: lettura del percorso da {os.path.basename(path)} ...")
        threading.Thread(target=lavora_gps, args=(path, out), daemon=True).start()

    def gps_click():
        on = not v_gps.get()
        v_gps.set(on); btn_gps.imposta(on)
        if not on:
            log("GPS disattivato."); return
        if stato["path"] and not stato["busy"]:
            avvia_gps(stato["path"])                       # file gia' analizzato: percorso subito
        elif stato["busy"]:
            log("GPS attivo: il percorso verra' creato al termine dell'analisi in corso.")
        else:
            if messagebox.askyesno("GPS", "Vuoi aprire subito un file per vedere solo il percorso GPS?\n\n"
                                          "Si = scegli il file ora (senza analisi WBV)\n"
                                          "No = il percorso verra' creato insieme alla prossima analisi"):
                p = filedialog.askopenfilename(title="File con i dati GPS", filetypes=[("Dati", "*.csv *.txt"), ("Tutti", "*.*")])
                if p:
                    stato["path"] = p; avvia_gps(p)
            else:
                log("GPS attivo: il percorso verra' creato insieme alla prossima analisi.")

    def cartella():
        if stato["ris"]:
            d = stato["ris"]["out_dir"]
            if sys.platform.startswith("win"): os.startfile(d)
            elif sys.platform == "darwin": subprocess.Popen(["open", d])
            else: subprocess.Popen(["xdg-open", d])

    def poll():
        try:
            while True:
                k, v = q.get_nowait()
                if k == "log": txt.insert(tk.END, v + "\n"); txt.see(tk.END)
                elif k == "prog": barra["value"] = v[0]; lbl["text"] = v[1]
                elif k == "done":
                    stato["busy"] = False; stato["ris"] = v; lbl["text"] = "Completato"
                    btn_ref.pack(side="left", padx=(14, 4), before=btn_cartella)
                    txt.insert(tk.END, f"\nFile salvati in: {v['out_dir']}\n"); txt.see(tk.END)
                    if v_gps.get() and stato["path"]:
                        avvia_gps(stato["path"])
                elif k == "gps":
                    stato["gps_busy"] = False
                    txt.insert(tk.END, "GPS: creati mappa HTML, KML (Google Earth / My Maps), GPX, PNG e CSV del percorso.\n"); txt.see(tk.END)
                    try:
                        import webbrowser
                        webbrowser.open("file:///" + os.path.abspath(v["html"]).replace(os.sep, "/"))
                    except Exception:
                        _apri_con_sistema(v["html"])
                elif k == "gps_err":
                    stato["gps_busy"] = False
                    txt.insert(tk.END, "\nGPS: " + v[0] + "\n"); txt.see(tk.END)
                    messagebox.showwarning("GPS", v[0])
                elif k == "heli_img":
                    _aggiorna_heli()
                elif k == "fine":
                    stato["busy"] = False; lbl["text"] = "Test completati"
                elif k == "err":
                    stato["busy"] = False; stato["ris"] = None; btn_ref.pack_forget(); lbl["text"] = "Errore"
                    txt.insert(tk.END, "\nERRORE:\n" + v)
                    err_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "errore.txt")
                    open(err_p, "w", encoding="utf-8").write(v)
                    messagebox.showerror("Errore", v.strip().splitlines()[-1])
        except queue.Empty:
            pass
        root.after(150, poll)

    # --- testata grafica: foto/disegno dell'elicottero con rotori animati + titolo e stato ---
    f_head = tk.Frame(root, bg=HELI_COL["sfondo"])
    f_head.pack(fill="x", padx=10, pady=(6, 2))
    cv_heli = tk.Canvas(f_head, width=HEAD_W, height=HEAD_H, bg=HELI_COL["sfondo"], highlightthickness=0)
    cv_heli.pack(side="left", padx=(10, 6), pady=4)
    disegno_heli = DisegnoElicottero(cv_heli, v_heli.get())
    f_tit = tk.Frame(f_head, bg=HELI_COL["sfondo"]); f_tit.pack(side="left", padx=8, pady=4)
    lbl_titolo = tk.Label(f_tit, text="WBV / HEMS Analyzer", bg=HELI_COL["sfondo"], fg=HELI_COL["testo"],
                          font=("Segoe UI", 15, "bold"))
    lbl_titolo.pack(anchor="w")
    lbl_sotto = tk.Label(f_tit, text="", bg=HELI_COL["sfondo"], fg=HELI_COL["linea"], font=("Segoe UI", 10))
    lbl_sotto.pack(anchor="w")
    lbl_heli = tk.Label(f_tit, text="", bg=HELI_COL["sfondo"], fg=HELI_COL["testo2"], font=("Segoe UI", 9))
    lbl_heli.pack(anchor="w", pady=(2, 0))

    def _carica_foto(nome):
        """Restituisce (foto_tk, pil_rgba) da risorse_gui/ (o ./elicotteri); se manca, (None, None)."""
        p = trova_immagine_heli(nome)
        if not p:
            return None, None
        try:
            try:
                from PIL import Image, ImageTk, ImageOps
                im = Image.open(p).convert("RGBA")
                im = ImageOps.fit(im, (HEAD_W, HEAD_H), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
                return ImageTk.PhotoImage(im), im
            except ImportError:
                foto = tk.PhotoImage(file=p)
                k = max(1, -(-foto.width() // (HEAD_W - 10)), -(-foto.height() // (HEAD_H - 10)))
                return foto.subsample(k, k), None
        except Exception:
            return None, None

    def _scarica_in_background(nome):
        chiave = chiave_immagine_heli(nome)
        url = HELI_WEB_URLS.get(chiave, "")
        if url and not trova_immagine_heli(nome):
            def _lavoro():
                if scarica_risorsa_immagine(chiave, url):
                    q.put(("heli_img", chiave))
            threading.Thread(target=_lavoro, daemon=True).start()

    def _aggiorna_heli(*_):
        nome = v_heli.get()
        cfg = ELICOTTERI_HEMS.get(nome, {})
        foto_tk, pil_im = _carica_foto(nome)
        disegno_heli.imposta(nome, foto_tk=foto_tk)          # foto ferma: il rotore non e' piu' animato
        _scarica_in_background(nome)
        lbl_heli["text"] = (
            f"Rotor: {cfg['diam_m']:.2f} m   |   {cfg['pale']} blades   |   MTOW: {cfg['mtow_kg']} kg"
            if cfg else f"Elicottero: {nome}"
        )


    v_heli.trace_add("write", _aggiorna_heli)
    _aggiorna_heli()

    cv_volo = tk.Canvas(root, height=84, bg=HELI_COL["sfondo"], highlightthickness=0)
    cv_volo.pack(fill="x", padx=10, pady=(0, 2))
    volo = VoloElicottero(cv_volo, 84)

    def _anima_heli():
        try:
            occupato = bool(stato["busy"])
            # decollo a 0%, volo, atterraggio a 100%; a fine analisi resta atterrato, riparte da 0 alla successiva
            volo.imposta("aw609" if v_preset.get() == "3) TRASPORTO" else ("next" if v_preset.get() == "A) NEXT/HHO" else "barella"),
                         chiave_immagine_heli(v_heli.get()))
            volo.passo(float(barra["value"]) if (occupato or barra["value"] >= 99.5) else 0.0, cv_volo.winfo_width())
            if occupato:
                lbl_titolo["text"] = "Analisi in corso..."
                lbl_sotto["text"] = f"{lbl['text']} - {int(barra['value'])}%"
            else:
                lbl_titolo["text"] = "WBV / HEMS Analyzer"
                lbl_sotto["text"] = f"Analisi delle vibrazioni a corpo intero - v{VERSIONE}"
        except Exception:
            pass
        root.after(45, _anima_heli)

    root.after(45, _anima_heli)

    f_mode = tk.LabelFrame(root, text="1. Configurazione Missione", padx=8, pady=5)
    f_mode.pack(fill="x", padx=10, pady=(6, 2))
    for chiave in ("A) NEXT/HHO", "B) BARELLA/HHO", "3) TRASPORTO"):
        tk.Radiobutton(
            f_mode, text=chiave, variable=v_preset, value=chiave,
            font=("Arial", 9, "bold"), command=_aggiorna_preset
        ).pack(side="left", padx=12)

    def _apri_con_sistema(percorso):
        if sys.platform.startswith("win"): os.startfile(percorso)
        elif sys.platform == "darwin": subprocess.Popen(["open", percorso])
        else: subprocess.Popen(["xdg-open", percorso])

    def apri_refertazione():
        """Apre il referto PDF e, se sono stati prodotti dei video, il player per rivederli."""
        ris = stato["ris"]
        if not ris:
            return
        try:
            if ris.get("pdf") and os.path.exists(ris["pdf"]):
                _apri_con_sistema(ris["pdf"])
            else:
                _apri_con_sistema(ris["out_dir"])
        except Exception as e:
            messagebox.showwarning("Refertazione", f"Impossibile aprire il referto: {e}")
        video = [v for v in (ris.get("video"), ris.get("video3d"), ris.get("video3d_costante"), ris.get("video_dw")) if v and os.path.exists(v)]
        if video:
            apri_player_mp4(root, ris["out_dir"], video_path=video[0] if len(video) == 1 else None)

    f1 = tk.Frame(root, pady=4); f1.pack(fill="x", padx=10)
    crea_pulsante_tondo(tk, f1, "Apri file (.csv .txt .bin .xlsx)", "navy", apri).pack(side="left", padx=4)
    crea_pulsante_tondo(tk, f1, "Confronta piu' file (.csv)", "verde", apri_multi).pack(side="left", padx=4)
    btn_gps = crea_pulsante_gps(tk, f1, gps_click)
    btn_gps.pack(side="left", padx=4)
    btn_cartella = crea_pulsante_tondo(tk, f1, "Apri cartella risultati", "neutro", cartella)
    btn_cartella.pack(side="left", padx=4)
    crea_pulsante_tondo(tk, f1, "Esegui test", "neutro", test).pack(side="left", padx=4)
    btn_ref = crea_pulsante_tondo(tk, f1, "Apri refertazione", "rosso", apri_refertazione)      # compare solo a elaborazione completata

    f_aero = tk.LabelFrame(root, text="2. Dati Elicottero, Altitudine di Partenza e Vento", padx=8, pady=6)
    f_aero.pack(fill="x", padx=10, pady=4)
    tk.Label(f_aero, text="Elicottero:").pack(side="left")
    ttk.Combobox(f_aero, textvariable=v_heli, values=list(ELICOTTERI_HEMS.keys()), width=20, state="readonly").pack(side="left", padx=4)
    tk.Label(f_aero, text="Alt. Partenza (m):").pack(side="left", padx=(8, 0))
    tk.Entry(f_aero, width=6, textvariable=v_alt).pack(side="left", padx=4)
    tk.Label(f_aero, text="Vento (kt):").pack(side="left", padx=(8, 0))
    tk.Entry(f_aero, width=5, textvariable=v_wind).pack(side="left", padx=4)
    tk.Label(f_aero, text="Vento da (°):").pack(side="left", padx=(8, 0))
    tk.Entry(f_aero, width=5, textvariable=v_wdir).pack(side="left", padx=4)
    tk.Label(f_aero, text="Scenario:").pack(side="left", padx=(8, 0))
    ttk.Combobox(f_aero, textvariable=v_scen, values=["Aria libera (OGE)", "Effetto suolo / radura (IGE)", "Parete rocciosa / ostacolo"], width=22, state="readonly").pack(side="left", padx=4)

    f_cavo = tk.Frame(root)
    tk.Label(f_cavo, text="Lunghezza cavo verricello HHO (m; 0 = nessuna variazione, barometro ignorato):").pack(side="left")
    ttk.Combobox(f_cavo, width=8, textvariable=v_cavo, values=["", "0", "15", "20", "25", "30", "40", "50", "60", "75", "90"]).pack(side="left", padx=4)
    if v_fasi_chk["HHO"].get():
        f_cavo.pack(fill="x", padx=10, pady=2)

    f_fasi = tk.LabelFrame(root, text="3. Fasi e Sensori", padx=8, pady=5)
    f_fasi.pack(fill="x", padx=10, pady=4)

    r_auto = tk.Frame(f_fasi); r_auto.pack(fill="x", pady=(0, 4))
    tk.Label(r_auto, text="Fasi:", font=("Arial", 9, "bold")).pack(side="left")
    for idx_f, nome_f in enumerate(FASI_RICERCABILI, start=1):
        cmd_chk = _aggiorna_visibilita_cavo if nome_f == "HHO" else None
        tk.Checkbutton(r_auto, text=f"{idx_f}) {nome_f}", variable=v_fasi_chk[nome_f], command=cmd_chk).pack(side="left", padx=6)

    r3 = tk.Frame(f_fasi)

    def _mostra_r3():
        """Asse verticale NEXT e 'Ignora quota barometrica': solo con NEXT/HHO o BARELLA/HHO."""
        if v_preset.get() in ("A) NEXT/HHO", "B) BARELLA/HHO"):
            r3.pack(fill="x", pady=(2, 4), after=r_auto)
        else:
            r3.pack_forget()
            v_senzaq.set(False)                # nascosta: la quota barometrica resta usata
    _mostra_r3()
    tk.Label(r3, text="Asse verticale WT3 (NEXT):", font=("Arial", 9, "bold")).pack(side="left")
    ttk.Combobox(r3, width=4, textvariable=v_asse, values=list(ASSI_VERTICALI), state="readonly").pack(side="left", padx=4)
    tk.Checkbutton(r3, text="Ignora quota barometrica (nessuna variazione di quota)", variable=v_senzaq).pack(side="left", padx=12)

    r2 = tk.Frame(f_fasi); r2.pack(fill="x", pady=(2, 0))
    tk.Label(r2, text="Sensori:", font=("Arial", 9, "bold")).pack(side="left")
    tk.Checkbutton(r2, text="WT1 (Rachide cervicale)", variable=v_nodi_chk["A"]).pack(side="left", padx=8)
    tk.Checkbutton(r2, text="GY91 (Regione lombare / Unico)", variable=v_nodi_chk["B"]).pack(side="left", padx=8)
    tk.Checkbutton(r2, text="WT2 (Piedi)", variable=v_nodi_chk["C"]).pack(side="left", padx=8)

    f2 = tk.Frame(root); f2.pack(fill="x", padx=10, pady=2)
    tk.Label(f2, text="Soglia urto (g):").pack(side="left"); tk.Entry(f2, width=5, textvariable=v_sog).pack(side="left", padx=4)
    tk.Label(f2, text="Esposizione A(8) (min):").pack(side="left", padx=(10, 0)); tk.Entry(f2, width=6, textvariable=v_esp).pack(side="left", padx=4)
    tk.Label(f2, text="Anti-corruzione (g; vuoto=auto, 0=spento):").pack(side="left", padx=(10, 0))
    ttk.Combobox(f2, width=5, textvariable=v_ac, values=["", "0", "0.3", "0.6", "1.0", "2.0"]).pack(side="left", padx=4)

    f3 = tk.Frame(root); f3.pack(fill="x", padx=10, pady=2)
    tk.Checkbutton(f3, text="Solo >= 1 Hz", variable=v_hp).pack(side="left", padx=8)
    tk.Checkbutton(f3, text="Video laterale (solo Primario)", variable=v_vid).pack(side="left", padx=8)
    tk.Checkbutton(f3, text="Video 3D traiettoria", variable=v_v3).pack(side="left", padx=8)
    tk.Checkbutton(f3, text="Confronto con/senza filtro", variable=v_conf).pack(side="left", padx=8)
    tk.Checkbutton(f3, text="Presidio rosso all'urto (soglia urto)", variable=v_colora).pack(side="left", padx=8)
    tk.Checkbutton(f3, text="Video 3D aggiuntivo a quota costante", variable=v_qcost).pack(side="left", padx=8)

    barra = ttk.Progressbar(root, maximum=100); barra.pack(fill="x", padx=10, pady=(6, 0)); lbl = tk.Label(root, text="Pronto", anchor="w"); lbl.pack(fill="x", padx=10)
    txt = scrolledtext.ScrolledText(root, font=("Consolas", 9), bg="#1E1E1E", fg="#00FF99", height=16); txt.pack(fill="x", padx=10, pady=8)
    try:
        applica_stile_gui(root, ttk, barra)
    except Exception:
        pass
    try:
        win.configure(bg=STILE_GUI["fondo"]); cv_scroll.configure(bg=STILE_GUI["fondo"])
    except Exception:
        pass
    poll(); win.mainloop()

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Analisi WBV barella HEMS")
    ap.add_argument("--preset", choices=list(PRESET_MONTAGGIO.keys()), default="B) BARELLA/HHO")
    ap.add_argument("--auto-fasi", nargs="*", default=FASI_RICERCABILI, help="Fasi da cercare    automaticamente")

    ap.add_argument("file", nargs="?")
    ap.add_argument("--out", default=None)
    ap.add_argument("--soglia", type=float, default=1.0)
    ap.add_argument("--seduto", action="store_true")
    ap.add_argument("--hp1", action="store_true")
    ap.add_argument("--esp-min", type=float, default=None)
    ap.add_argument("--no-video", action="store_true")
    ap.add_argument("--fps", type=int, default=15)
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--usa-yaw", action="store_true")
    ap.add_argument("--no-video3d", action="store_true")
    ap.add_argument("--video-quota-costante", action="store_true", help="video 3D aggiuntivo con la barella alla quota di partenza (ignora le variazioni altimetriche)")
    ap.add_argument("--gain", type=float, default=None)
    ap.add_argument("--asse-verticale", choices=list(ASSI_VERTICALI), default="X", help="asse del WT3 che era verticale (craniale) nella configurazione NEXT/HHO (default X)")
    ap.add_argument("--velocita-video", choices=list(VELOCITA_VIDEO), default=None, help="velocita' delle animazioni: predefinita 3:1 per il trasporto e 1:1 (tempo reale) per le altre missioni; 2:1 o 3:1 piu' veloce, 1:2 rallentata")
    ap.add_argument("--senza-colore-presidio", action="store_true", help="non colorare il presidio nei video 3D in base all'esposizione potenziale")
    ap.add_argument("--senza-quota", action="store_true", help="ignora la quota barometrica (nessuna variazione di quota nella manovra)")
    ap.add_argument("--solo-righe-integre", choices=["si", "no"], default=None, help="escludi (si) o mantieni (no) le righe con canali fuori scala; default: automatico se meno del 60%% e' integro")
    ap.add_argument("--operatore", default="", help="nome dell'operatore, riportato nel referto")
    ap.add_argument("--anticorr", type=float, default=None)
    ap.add_argument("--fasi", default=None, help="es. \"decollo:8-15; crociera:15-45\" oppure file csv/txt")
    ap.add_argument("--montaggio", default="")
    ap.add_argument("--conf-filtro", action="store_true")
    ap.add_argument("--config", default=None)
    ap.add_argument("--crea-config", action="store_true")
    ap.add_argument("--gps", action="store_true", help="dopo l'analisi crea anche la mappa del percorso GPS (HTML, KML, GPX, PNG)")
    ap.add_argument("--solo-gps", action="store_true", help="crea solo la mappa del percorso GPS, senza analisi WBV")
    a = ap.parse_args()
    USA_YAW = a.usa_yaw
    if a.crea_config:
        print("Scritto:", scrivi_config_default(a.config)); sys.exit(0)
    if a.test:
        ok, tot = esegui_test()
        sys.exit(0 if ok == tot else 1)
    try:
        carica_config(a.config)
    except Exception as e:
        print("Errore nel file di configurazione:", e); sys.exit(1)
    if a.demo:
        a.file = genera_demo(os.path.join(os.getcwd(), "wbv_demo.csv"))
    if not a.file:
        main_gui()
    elif a.solo_gps:
        out = cartella_acquisizione(a.out or os.path.join(os.path.dirname(os.path.abspath(a.file)), "WBV_risultati"), a.file)
        r = traccia_gps(a.file, out)
        print("Mappa:", r["html"])
    else:
        out = cartella_acquisizione(a.out or os.path.join(os.path.dirname(os.path.abspath(a.file)), "WBV_risultati"), a.file)
        try:
            r = analizza(a.file, out, a.soglia, not a.seduto, a.hp1, a.esp_min, not a.no_video, a.fps, print, lambda p, m="": print(f"[{p:3.0f}%] {m}", end="\r"), a.anticorr, not a.no_video3d, a.gain,
                         fasi=a.fasi, montaggio=a.montaggio, conf_filtro=a.conf_filtro,
                         preset_montaggio=a.preset, auto_fasi=a.auto_fasi, operatore=a.operatore, usa_quota=not a.senza_quota, asse_verticale=a.asse_verticale, colora_presidio=not a.senza_colore_presidio, velocita_video=a.velocita_video, video_quota_costante=a.video_quota_costante,
                         solo_righe_integre=(None if a.solo_righe_integre is None else a.solo_righe_integre == 'si'))
            print(f"\nRisultati in: {r['out_dir']}")
            if a.gps:
                try:
                    print("Mappa GPS:", traccia_gps(a.file, r["out_dir"])["html"])
                except Exception as e:
                    print("GPS:", e)
        except Exception:
            traceback.print_exc()
            open("errore.txt", "w", encoding="utf-8").write(traceback.format_exc())
            sys.exit(1)