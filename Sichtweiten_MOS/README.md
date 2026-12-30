# Wetter-Prognose-Portal – MOSMIX Sichtweiten & ICON-D2 Deutschland

Dieses Projekt bündelt drei DWD-Open-Data-Auswertungen unter einer gemeinsamen Weboberfläche mit **Top-Menü**:

1. **👁️ MOSMIX Sichtweiten (ST / SN / TH):** Stündliche `MOSMIX_L`-Vorhersagen (`VV` und `VV10`) für alle **306 Stationen** in Sachsen-Anhalt (85), Sachsen (106) und Thüringen (115).
2. **🗺️ ICON-D2 Deutschland (48h):** Flächendeckende Deutschland-Karten (~2,5 km Auflösung) für **Temperatur (2 m)**, **akkumulierter Niederschlag**, **Schneehöhe**, **Schneehöhenänderung (`Δ H_SNOW`)**, **Schneefallgrenze (`SNOWLMT`, Det.)**, **Nullgradgrenze (`HZEROCL`, Det.)**, **Schneefall (`SNOW_GSP + SNOW_CON`, mm WÄ, Det. & EPS)**, **gefrierender Regen (`FRZ_RAIN`, Det.)**, **6h Windböen (`VMAX_10M`, km/h, Det. & EPS)**, **Bedeckungsgrad (`CLCT`, %, Det. & EPS)** sowie **6h/12h Sonnenscheindauer (Det., aus `ASWDIR_S`)** – inklusive optionalem **DWD Live-Radar (`HymecNG`)** als Beobachtungs-Abgleich.
3. **🌍 ICON-EU Europa (120h):** 5-Tage-Vorhersage von der Atlantikküste bis Warschau und von Rom bis Norddänemark – **Temperatur (2 m)**, **akk. Niederschlag**, **Schneehöhe** (nur Hauptlauf), **Schneefallniederschlag (`SNOW_GSP + SNOW_CON`, mm WÄ)**, **Schneefallgrenze (`SNOWLMT`, Det.)**, **Nullgradgrenze (`HZEROCL`, Det.)**, **6h Windböen (`VMAX_10M`, km/h, Det. & EPS)** und **24h Sonnenscheindauer (Det., aus `ASWDIR_S`)** als **Hauptlauf (3h)** und **40-Member-Ensemble (`icon-eu-eps`, 6h)**, inkl. gemeinsamem **≤ 2-GB-Cache-Limit (`1900 MiB`)** mit ICON-D2.

---

## Schnellstart (empfohlen)

- **macOS Doppelklick:** `Sichtweiten_Karte_starten.command` starten – der lokale Server öffnet automatisch `http://127.0.0.1:8765/`.
- **Oder im Terminal:**
  ```bash
  cd /Users/lucakonig/Documents/Privat/Programmiern/Forcast/Sichtweiten_MOS
  /opt/miniconda3/bin/python3 wetter_portal_server.py
  ```
  > Hinweis: Für ICON-D2 wird `/opt/miniconda3/bin/python3` genutzt, weil dort `eccodes`, `numpy`, `scipy` und `Pillow` installiert sind.

---

## Modul 1: ICON-D2 Deutschland (`/icon-d2`)

- **Parameter:**
  - `Temperatur (2 m)` (`T_2M`, °C)
  - `Akk. Niederschlag` (`TOT_PREC`, mm ab Laufstart)
  - `Schneehöhe` (`H_SNOW`, cm)
  - `Schneehöhenänderung` (`H_SNOW(t) − H_SNOW(0)` in cm, im Ensemble **pro Member** berechnet)
  - `Schneefallgrenze` (`SNOWLMT`, m ü. NN, **nur Hauptlauf**; Missing Values innerhalb der Domain werden als eigener Chip **„≤ Boden (Schnee)“** ohne Bilinear-Artefakte dargestellt)
  - `Nullgradgrenze (0 °C)` (`HZEROCL`, m ü. NN, **nur Hauptlauf**; `-999`-Sentinels im kalten Bereich werden auf `HSURF` abgebildet)
  - `Schneefall (mm WÄ)` (`SNOW_GSP + SNOW_CON`, mm Wasseräquivalent, **Hauptlauf & 20 EPS-Member**)
  - `Gefr. Regen` (`FRZ_RAIN`, mm, **nur Hauptlauf**)
  - `Windböen (6h)` (`VMAX_10M`, 6h-Maximum aus 1h-Einzeldateien in **km/h**, **Hauptlauf & 20 EPS-Member**)
  - `Bedeckungsgrad` (`CLCT`, Gesamtbedeckung in **%**, **Hauptlauf & 20 EPS-Member**)
  - `Sonnenschein (6h)` / `Sonnenschein (12h)` (**nur Hauptlauf**, in **h**, abgeleitet aus direkter Solarstrahlung `ASWDIR_S` und astronomisch/Meinel-Clear-Sky nach WMO-Schwelle `120 W/m²`; Nachtstunden werden ohne Download direkt auf `0,0 h` gesetzt)
- **Live-Radar-Abgleich (`📡 Live-Radar`):**
  - Lädt auf Wunsch das aktuelle 5-Minuten-DWD-Radarkomposit **`HymecNG`** (ODIM_H5, ~75 KB, 5 min TTL) per Nearest-Neighbor ohne `legend`-Segfault (`netCDF4` + `pyproj`).
  - Zeigt Niederschlagsarten (Sprühregen, Regen, gefr. Sprühregen/Regen, Schneeregen, Schnee, Graupel, Hagel) direkt über der Karte sowie eine aus `HSURF` abgeleitete **beobachtete Höhenlage** (z. B. Schneeregen-Median & Schnee-Untergrenze).
- **Modi (Hauptlauf + 20 Ensemble-Member):**
  - `Hauptlauf`, `EPS Mittel`, `Median (P50)`, `P10`, `P90`, `Spread (P90−P10)` und **`Wahrscheinlichkeit (%)`**
  - Bei `Wahrscheinlichkeit (%)`: Schnellwahl-Schwellen (z. B. Frost `< 0 °C`, `RR ≥ 5 mm`, `Schnee ≥ 5 cm`, `Δ ≥ +5 cm`, Tauwetter `Δ ≤ −2 cm`) sowie frei wählbare Schwelle (`≥` / `≤`).
- **Karten-Optionen & Isolinien:**
  - Schlichte **Höhenkarte** mit sanftem Hillshade (aus `HSURF` & `FR_LAND`), ein-/ausblendbar
  - **Isolinien** (ein-/ausblendbar, bleiben auch bei reduzierter Overlay-Deckkraft und angepasster Farbskala scharf):
    - **Temperatur (2 m):** alle **5 °C-Isothermen** (mit hervorgehobener blauer **0 °C-Isotherme**)
    - **Akk. Niederschlag:** Linien gleichen Niederschlags bei **5, 10, 15, 20, 30, 50, 80, 100 und 150 mm**
    - **Schneefallgrenze / Nullgradgrenze:** Höhenlinien bei **200–4000 m** (`1000 m` und `2000 m` hervorgehoben)
  - **Ländergrenzen** (alle 16 Bundesländer), ein-/ausblendbar
  - **Wichtige Städte** (+ Brocken, Fichtelberg, Zugspitze), ein-/ausblendbar
  - **Zeitschrittweite `6h` / `3h` / `1h`:** umschaltbar direkt am Slider (`0–48 h`)
  - **Zoom & Pan (`1×` bis `6×`):** Mausrad, Doppelklick oder Buttons (`＋`/`−`/`↺`) zum Reinzoomen, bei Zoom > 1× per Ziehen verschieben; Grenzen, Städte und Punkt-Pin skalieren fein mit
  - **Karten-Großansicht (`⛶ Großansicht`, Taste `F` / `Esc`):** blendet Header/Navigation aus, rendert die Karte über die volle Breite mit höherer Auflösung (`1280 px` / Zoom `1400 px`) und zeigt rechts unten einen kompakten Punkt-Wert-Streifen mit `↓ Details`-Sprung
  - Deckkraft-Slider für das Wetter-Overlay (`20–100 %`)
- **Punkt-Analyse per Klick auf die Karte:**
  - Zeigt Modellhöhe (`HSURF`), Hauptlauf-Wert, Ensemble-Mittel/Median, `P10–P90`, Spread und Wahrscheinlichkeit
  - Bei **Schneefallgrenze / Nullgradgrenze**: Vergleich zur Modellhöhe (`HSURF`), automatisch ermittelte Niederschlagsphase, Begleitwert (`HZEROCL`/`SNOWLMT`, falls im Cache) sowie gestrichelte `HSURF`-Referenzlinie und `≤ Boden`-Marker im Zeitverlauf
  - Bei aktivem Live-Radar: beobachtete Niederschlagsart (`HymecNG`) am geklickten Punkt
  - **SVG-Verteilung aller 20 Ensemble-Member** + **0–48 h Zeitverlauf** (Hauptlauf & `P10–P90`-Band)
- **Download-Optimierung & striktes `< 2 GB` Cache-Limit (`1900 MiB`):**
  - **24 Download-Worker (32 für 6h-Windböen-EPS)** mit HTTP/1.1 Keep-Alive (`maxsize=56`) und **2-Schritt-Pipelining** über einen gemeinsamen Pool (~**15,9 MB/s** gegen `opendata.dwd.de`, ~3–4× schneller als vorher; alle 40/20 Member × 6h verlustfrei).
  - **Schneller EPS-Cache (`float16` + `zstd`):** 30–80× schnelleres Schreiben und deutlich geringerer Platzbedarf als `.npz` (ältere `.npz`-Dateien bleiben abwärtskompatibel lesbar).
  - Ein gemeinsamer Cache-Lock über ICON-D2, ICON-EU und das Radar hält den gesamten `cache/`-Ordner (inkl. `base_relief.png` und `radar_hymecng_latest.h5`) strikt unter **1900 MiB (~1,99 GB dezimal, also garantiert `< 2,00 GB` im macOS Finder)**.
  - Über das Preload-Menü oben rechts lassen sich direkt vorladen:
    - **Alle Hauptläufe (3h + Böen 1h)**
    - **Alle Parameter + EPS 6h** (ohne das große Böen-EPS)
    - **Alles komplett** (inkl. Böen-EPS 6h bei ICON-D2)
    - **Aktueller Parameter EPS** (bei ICON-EU wahlweise `0–72h`, `12h`-Raster oder komplett `0–120h`, inkl. `Windböen 6h` EPS)
  - Der Hintergrund-Preloader zeigt eine Live-Fortschrittsleiste mit **Stopp**-Button. Ein striktes **1900-MiB-Cache-Limit** bereinigt ältere Läufe automatisch (zusätzlich gibt es **„Alte Läufe leeren“** unter der Legende).
- **Anpassbare Farbskala:**
  - Über **„🎨 Skala anpassen“** direkt unter der Farblegende lassen sich **`Min`**, **`Max`**, **`Ausblenden <`** (Transparenz-Schwelle) und das **Farbschema** (`Standard`, `Niederschlag (Stufen: Blau–Grün–Gelb–Rot–Violett)`, `Kalt → Warm`, `Blau → Violett`, `Viridis`, `Inferno`, `Divergierend`) pro Parameter und Modus frei einstellen und werden im Browser (`localStorage`) gespeichert.
  - **Temperaturstufen (`2 °C` / `1 °C` / `Glatt`):** direkt neben „Skala anpassen“ umschaltbar – klare Farbbänder mit deutlicher Frostgrenze bei `0 °C`.
  - **Niederschlag-Stufenskala (`🌧️ Stufen-Skala`):** 1-Klick-Umschaltung auf diskrete Stufen (`0,1 / 1 / 2 / 3 / 5 / 7 / 10 / 15 / 20 / 25 / 30 / 40 / 50 / … / 500 mm`), ebenfalls weiter über `Min`/`Max` anpassbar.
  - Bei `Schneehöhenänderung` (`dh_snow`) bleibt `0` automatisch als neutrale Mitte verankert, solange `Min < 0 < Max` gilt.

---

## Modul 2: MOSMIX Sichtweiten ST/SN/TH (`/mosmix`)

- Lädt `MOSMIX_L`-Einzelstationen (`VV` in m/km, `VV10` in %) – `MOSMIX_S` enthält kein `VV10`.
- Schneller Abruf per **`urllib3` HTTP Keep-Alive** und **12 parallelen Workern** direkt über den Button **„🔄 Neueste Daten laden“** auf der Website.
- Interaktive Karte mit **Großansicht (`⛶ Großansicht`, Taste `F` / `Esc`)**, Zeitslider, Play/Pause, `72h-Extrem`, Bundesland-/Such-/Nebelfilter, sortierbarer Tabelle und **optionaler Y-Grenze** im Sichtweiten-Diagramm (`Auto`, `1 km`, `2 km`, `5 km`, `10 km`, `Eigene (m)`).
- Exportierte Dateien in `output/`:
  - `sichtweiten_karte.html` (auch direkt per Doppelklick als `file://` nutzbar, dann ohne Live-Reload & ohne ICON-D2-Tab)
  - `sichtweiten_st_sn_th_72h.csv` (alle Stundenwerte)
  - `sichtweiten_stationen_summary.csv` (Stations-Zusammenfassung)

Manueller Abruf ohne Server:
```bash
python3 update_mosmix_visibility.py
```

---

## Ordnerstruktur

- `wetter_portal_server.py` – Einheitlicher lokaler Webserver für alle drei Module
- `icon_d2_engine.py` – ICON-D2/EPS-Download, ecCodes-GRIB2-Dekodierung, Regridding, Höhenkarte & PNG-Rendering
- `icon_eu_engine.py` – ICON-EU/EPS-Download (40 Member, 120h, inkl. Schneefallniederschlag)
- `templates/icon_d2_view.html` – Weboberfläche für ICON-D2 Deutschland
- `templates/icon_eu_view.html` – Weboberfläche für ICON-EU Europa
- `update_mosmix_visibility.py` – MOSMIX_L-Skript & HTML-Generator
- `Sichtweiten_Karte_starten.command` – macOS-Doppelklick-Starter
- `data/` – Bundesland-/Europa-Grenzen, Stationsliste & Gitter-Caches (`icon_d2_grid_cache.npz`, `icon_eu_grid_cache.npz`)
- `cache/` – Höhenkarten, Live-Radar (`radar_hymecng_latest.h5`) & gecachte Felder (`icon_d2/` + `icon_eu/`, gemeinsames 1900-MiB- / `< 2 GB`-Limit)
