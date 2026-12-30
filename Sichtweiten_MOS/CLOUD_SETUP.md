# ☁️ Vollautomatischer Cloud-Cache (GitHub Actions → Google Drive → Mac)

Mit dieser Einrichtung lädt ein kostenloser GitHub-Cloud-Server **4× täglich automatisch alle 00Z / 06Z / 12Z / 18Z Läufe** (ICON-D2, ICON-EU, ECMWF AIFS, DWD AICON – alle Parameter, Böen im 2h-Schnellmodus, inkl. vorberechneter EPS-Statistiken) in dein **Google Drive** – auch wenn dein Mac komplett aus ist.

Auf deinem Mac holt sich das Portal die fertigen Daten dann über `rclone` in Sekunden (mit voller Internet-Geschwindigkeit, ohne Hintergrund-Belastung). Alle nicht vorgeladenen Stunden (z. B. 1h-Schritte oder exakte 1h-Böen) kannst du auf der Website weiterhin jederzeit einzeln nachladen.

---

## Einmalige Einrichtung (ca. 5 Minuten)

### Schritt 1: `rclone` auf deinem Mac installieren & mit Google Drive verbinden

Öffne das **Terminal** auf deinem Mac und führe aus:

```bash
brew install rclone
```
*(Falls Homebrew nicht installiert ist: `curl https://rclone.org/install.sh | sudo bash`)*

Danach einmalig dein Google Drive als Remote namens `gdrive` verknüpfen:

```bash
rclone config
```

Folge den kurzen Fragen im Terminal:
1. `n` (New remote) → Name eingeben: **`gdrive`**
2. Storage-Typ: **`drive`** (Google Drive) eingeben
3. `client_id` → einfach **Enter** (leer lassen)
4. `client_secret` → einfach **Enter** (leer lassen)
5. `scope` → **`1`** (Full access)
6. `service_account_file` → **Enter**
7. `Edit advanced config?` → **`n`**
8. `Use web browser to automatically authenticate?` → **`y`** → im Browser mit deinem Google-Konto anmelden & bestätigen
9. `Configure as Shared Drive?` → **`n`**
10. `Keep this "gdrive" remote?` → **`y`**, dann **`q`** zum Beenden.

Kurz testen (erstellt den Ordner `ForecastCache` auf deinem Google Drive):

```bash
rclone mkdir gdrive:ForecastCache
rclone lsd gdrive:
```

---

### Schritt 2: Privates GitHub-Repository anlegen & hochladen

1. Erstelle (falls noch nicht vorhanden) ein kostenloses Konto auf **https://github.com**.
2. Klicke oben rechts auf **`+` → `New repository`**:
   - Name: z. B. **`wetter-portal-cloud`**
   - Sichtbarkeit: **`Private`** (nur für dich sichtbar – 2.000 kostenlose Actions-Minuten/Monat; falls das Kontingent irgendwann nicht reichen sollte, kannst du in den Repo-Settings jederzeit mit 1 Klick auf `Public` umstellen, dein Google-Drive-Token bleibt dabei immer geheim!)
   - **Keine** README / .gitignore anhaken → auf **Create repository** klicken.
3. Im Mac-Terminal den Projektordner einmalig zu GitHub hochladen (`.gitignore` schützt automatisch deine Notizen und lädt keinen lokalen Cache hoch!):

```bash
cd /Users/lucakonig/Documents/Privat/Programmiern/Forecast
git init
git branch -M main
git add .
git commit -m "Wetter-Portal Cloud-Cache Setup"
git remote add origin https://github.com/<DEIN-GITHUB-NAME>/wetter-portal-cloud.git
git push -u origin main
```

---

### Schritt 3: Google-Drive-Zugang sicher als GitHub Secret hinterlegen

1. Zeige auf deinem Mac den Inhalt deiner `rclone.conf` an und kopiere den gesamten Text:

```bash
cat ~/.config/rclone/rclone.conf
```

2. Öffne auf GitHub dein Repository → **Settings** → links **Secrets and variables** → **Actions** → **New repository secret**:
   - Name: **`RCLONE_CONF`**
   - Secret: den eben kopierten Text aus `rclone.conf` einfügen → **Add secret**.

3. **Ersten Cloud-Lauf sofort testen:**
   - Gehe im GitHub-Repo auf den Tab **Actions** → links **Wetter-Portal Cloud-Cache (Google Drive)** → rechts **Run workflow** → **Run workflow**.
   - Nach einigen Minuten liegen die ersten fertigen Läufe in `gdrive:ForecastCache`!
   - Danach laufen die Zeitpläne automatisch zu allen 4 Hauptterminen (`00Z`, `06Z`, `12Z`, `18Z`).

---

### Schritt 4: Im Portal synchronisieren

1. Starte dein Portal wie gewohnt (`Sichtweiten_Karte_starten.command`).
2. Im **Start-Assistenten** ganz oben siehst du jetzt den Bereich **☁️ Cloud-Cache (Google Drive via rclone)** mit allen fertigen Läufen auf deinem Google Drive.
3. Klicke auf **☁️ Jetzt aus Cloud synchronisieren** (oder aktiviere den Haken **Auto-Sync beim Portal-Start**, damit es ab sofort automatisch beim Start passiert!).

---

## 📱 Bonus: Portal vom Tablet oder Handy abrufen

### Im Heim-WLAN (0 Aufwand – funktioniert sofort!)
Der Portal-Server lauscht automatisch auch im lokalen WLAN (`0.0.0.0:8765`).
- Beim Starten des Portals wird dir sowohl im Terminal als auch direkt im **Start-Assistenten** die Adresse angezeigt, z. B.:
  **`http://192.168.178.42:8765/`**
- Tippe diese Adresse einfach im Browser auf deinem iPad, Tablet oder Handy (im selben WLAN) ein und speichere sie als Lesezeichen / Home-Bildschirm-Icon.

### Optional: Auch von unterwegs (wenn der Mac zu Hause an ist)
Installiere auf Mac **und** Handy/Tablet die kostenlose App **Tailscale** (https://tailscale.com) und melde dich auf beiden Geräten mit demselben Konto an. Danach erreichst du dein Portal auch im Mobilfunknetz sicher über `http://<deine-tailscale-mac-ip>:8765/` – ganz ohne Router-Freigaben.

---

### Hinweis zu GitHub-Cronjobs
GitHub pausiert zeitgesteuerte Workflows automatisch, wenn **60 Tage lang kein Commit** im Repository erfolgte. Du bekommst dann eine kurze E-Mail von GitHub und kannst den Workflow mit 1 Klick im Tab **Actions** wieder aktivieren.
