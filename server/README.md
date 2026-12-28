# Server für eigene Themes

Ein einzelnes Python-Programm ([`app.py`](app.py)), nur Standardbibliothek plus `jsonschema`.
Es nimmt Themes aus Display Engine an, prüft sie und zeigt sie in einem Dashboard zur
Freigabe von Hand. Freigegebene Themes schreibt es in dieses Repository.

```
Display Engine ──(GitHub-Anmeldung, Upload)──▶ Server ──(nach Freigabe)──▶ GitHub-Repository
                                                 ▲                                 │
                                   Verwaltung: /admin                      index.json → „Entdecken“
```

- Display Engine: `POST /api/submissions` (Upload), `GET /api/submissions` (eigene Einreichungen),
  `GET /api/config`.
- Dashboard: `/admin`. Anmeldung mit GitHub, nur Namen aus `ADMINS`. Zeigt Vorschau, jede
  Datei (Bilder, Videos, Töne), alle Texte und `theme.json`. Knöpfe **Freigeben**, **Ablehnen**
  (mit Grund) und **Sperren**.
- Nach einer Entscheidung wird die hochgeladene Datei auf dem Server gelöscht; nur die Angaben
  bleiben.

## 1. GitHub OAuth App

GitHub → *Settings* → *Developer settings* → *OAuth Apps* → *New OAuth App*:

| Feld | Wert |
|---|---|
| Application name | Display Engine |
| Homepage URL | `https://github.com/VeridonNetzwerk/display-engine` |
| Authorization callback URL | `https://themes.example.org/admin/callback` |
| **Enable Device Flow** | anhaken |

Danach *Generate a new client secret*. Die **Client ID** kommt nach `GITHUB_CLIENT_ID`, das
Secret nach `GITHUB_CLIENT_SECRET`.

Die Client ID ist nicht geheim. Display Engine fragt sie beim Server ab (`/api/config`), sie
muss also nicht ins Programm eingebaut werden. Die App fordert keine Berechtigungen an (leerer
Scope), sie liest nur den öffentlichen Namen.

## 2. Bot-Token

GitHub → *Settings* → *Developer settings* → *Personal access tokens* → *Fine-grained tokens* →
*Generate new token*:

- *Repository access*: **Only select repositories** → `display-engine-themes`
- *Permissions* → *Repository permissions* → **Contents: Read and write** (Metadata: read
  wird automatisch gesetzt). Sonst nichts.
- Ablaufdatum setzen und rechtzeitig erneuern. Ist das Token abgelaufen, schlägt nur das
  Freigeben fehl; nichts geht verloren.

Das Token kommt nach `GITHUB_BOT_TOKEN`.

## 3. Hosting (Beispiel: Pterodactyl)

Der Server läuft überall, wo Python 3 läuft. Als Beispiel ein Pterodactyl-Server mit einem
allgemeinen **Python-Egg** (z. B. „Python Generic“ aus den
Pelican-/Parkervcp-Eggs). Die Namen der Egg-Variablen können je nach Version abweichen;
gemeint ist:

| Egg-Variable | Wert |
|---|---|
| Git Repo Address (`GIT_ADDRESS`) | `https://github.com/VeridonNetzwerk/display-engine-themes` |
| Install Branch (`BRANCH`) | `main` |
| Auto Update (`AUTO_UPDATE`) | `1`. Holt beim Start die neueste Fassung |
| App py file (`PY_FILE`) | `server/app.py` |
| Requirements file (`REQUIREMENTS_FILE`) | `server/requirements.txt` |

- **Port:** Der Server hört auf dem zugewiesenen Port (`SERVER_PORT` setzt Pterodactyl selbst).
- **Ressourcen:** 256 MB RAM und 1 CPU reichen. Speicher: Platz für die wartenden Themes
  (höchstens `MAX_PENDING_TOTAL` × `MAX_UPLOAD_MB`, also 5 GB bei den Vorgaben).
- **Speicherplatz des Repositorys:** Unter Pterodactyl entfernt der Server nach dem ersten Start
  Themes, Vorschaubilder und deren Git-Verlauf aus dem Container (`server/slim.py`) und lädt sie bei
  späteren Updates auch nicht mehr herunter. Für Regeln und Duplikat-Suche behält er kleine Auszüge
  in `data/katalog/`. Abschalten: `SLIM_CHECKOUT=0`.
- **Einstellungen:** Pterodactyl gibt nur die Variablen des Eggs in den Container. Deshalb im
  Dateimanager `server/server.env.example` als **`server.env`** in den Hauptordner kopieren
  (neben `README.md`) und ausfüllen. Die Datei steht in `.gitignore`, ein `git pull` lässt sie
  in Ruhe.
- **Daten:** in `data/` (Einreichungen, Sperrliste, Sitzungen, Bewertungen in `votes.json`, Meldungen in `reports.json`). Diesen Ordner sichern; ohne ihn
  sind wartende Einreichungen und Sperren weg, die veröffentlichten Themes liegen aber
  ohnehin auf GitHub.

Beim Start schreibt der Server in die Konsole, welche Einstellungen fehlen. Ohne
`GITHUB_CLIENT_ID` oder `GITHUB_BOT_TOKEN` meldet `/api/config` „nicht eingerichtet“, und
Display Engine zeigt das dem Nutzer an.

### Sicherheit auf einem gemeinsamen Server

- Der Container sieht nur seinen eigenen Ordner, nicht den Rest des Servers.
- Der Server führt aus hochgeladenen Themes nichts aus: Er liest das ZIP, prüft die Dateien nach
  ihrem Inhalt und speichert es unverändert. Videos und Bilder werden im Dashboard nur
  angezeigt, mit einer Content-Security-Policy, die Skripte verbietet.
- Uploads sind auf `MAX_UPLOAD_MB` begrenzt; ohne GitHub-Anmeldung wird nichts angenommen.

## 4. HTTPS und Adresse

Display Engine spricht nur HTTPS. Der Python-Server selbst kann kein HTTPS. Davor gehört ein
Reverse Proxy, der das Zertifikat hat:

1. **DNS:** deine Adresse (hier `themes.example.org`) als A-Eintrag auf die öffentliche IP des
   Servers (oder als CNAME auf einen Namen, der schon dorthin zeigt).
2. **Proxy** auf dem Server selbst (nicht im Container), z. B. Caddy, das Zertifikate selbst holt:

   ```
   themes.example.org {
       reverse_proxy 127.0.0.1:<Pterodactyl-Port>
       request_body {
           max_size 30MB
       }
   }
   ```

   oder nginx (Zertifikat z. B. mit certbot):

   ```nginx
   server {
       listen 443 ssl;
       server_name themes.example.org;
       ssl_certificate     /etc/letsencrypt/live/themes.example.org/fullchain.pem;
       ssl_certificate_key /etc/letsencrypt/live/themes.example.org/privkey.pem;
       client_max_body_size 30m;
       location / {
           proxy_pass http://127.0.0.1:<Pterodactyl-Port>;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-For $remote_addr;
           proxy_request_buffering on;
       }
   }
   ```

   Läuft auf dem Server schon nginx, reicht ein weiterer `server`-Block.
3. Alternativ ein **Cloudflare Tunnel** (`cloudflared`), wenn Port 443 nicht frei erreichbar ist.
   Dann muss am Router nichts geöffnet werden. Achtung: Cloudflare (kostenlos) lässt nur
   Uploads bis 100 MB durch; das reicht.
4. In `server.env`: `PUBLIC_URL=https://themes.example.org` und `TRUST_PROXY=1`.
   `TRUST_PROXY=1` nur setzen, wenn der Port des Containers **nicht** direkt aus dem Internet
   erreichbar ist, sonst könnte jemand seine IP fälschen. Die IP wird ohnehin nur gehasht und
   gekürzt bei der Einreichung gespeichert; die Limits zählen je GitHub-Konto.

Prüfen: `https://themes.example.org/api/health` muss `"ok": true` liefern, dann
`https://themes.example.org/admin` öffnen und mit GitHub anmelden.

## Andere Adresse

Display Engine fragt die Adresse, die beim Bauen eingebaut wurde. Ein eigener Build kann eine
andere Adresse einbauen: Umgebungsvariable `DE_SHARE_URL` beim Bauen setzen.

## Lokal testen

```
pip install -r server/requirements.txt
PUBLIC_URL=http://127.0.0.1:8080 python server/app.py
```

Ohne echte GitHub-Daten startet der Server, meldet aber „nicht eingerichtet“.

## Bewertungen

`GET /api/votes` liefert für jedes Theme `[Likes, Dislikes, Likes der letzten 30 Tage,
Dislikes der letzten 30 Tage]` (für „Im Trend“); mit `Authorization: Bearer …`
dazu die eigenen Stimmen. `POST /api/votes` mit `{"theme": "<id>", "vote": 1 | -1 | 0}` setzt
oder entfernt die eigene Stimme. Abstimmen geht nur angemeldet, nicht mit gesperrtem Konto und
erst ab `MIN_ACCOUNT_DAYS` Kontoalter (wie beim Einreichen), höchstens 300 Stimmen pro Stunde und
Konto, und nur für veröffentlichte Themes. Gespeichert wird pro Theme nur die GitHub-Konto-ID mit
ihrer Stimme.

## Displays

Bei einem Display, das noch nie mit Display Engine geprüft wurde, fragt die App einmal, ob alles
richtig aussieht (`GET /api/displays?model=…` sagt, ob noch gefragt werden soll: bis zu drei
Antworten je Modell). Die Antwort kommt mit `POST /api/displays` ohne Konto und steht im Dashboard
unter „Displays“ (`data/displays.json`).

Gegen Unfug: Eine Antwort markiert nichts von selbst als geprüft. Je Adresse (bei IPv6 je /64)
zählen ein Eintrag je Modell und höchstens drei Modelle; „Antworten verwerfen“ öffnet die Frage
wieder. Ob wirklich ein Display angeschlossen war, kann der Server nicht prüfen.

## Meldungen

In „Entdecken“ kann man ein Theme melden. `POST /api/reports` mit
`{"theme": "<id>", "reason": "copyright" | "offensive" | "broken" | "spam" | "other", "text": "…"}`
(Text höchstens 500 Zeichen, bei `other` Pflicht). Anmeldung ist freiwillig (`Authorization: Bearer`);
gesperrte Konten dürfen nicht melden. Je IP 20 Meldungen pro Stunde, je IP oder Konto und Theme
zählt eine offene Meldung.

Im Dashboard unter „Meldungen“: **Erledigt** schließt die Meldungen, das Theme bleibt.
**Theme entfernen** löscht Datei, Vorschau und `meta/<id>.json` mit einem Commit; der Katalog
wird danach vom Workflow neu gebaut.

## Sperren

Beim Sperren wählt man die Dauer (1 Stunde, 1 Tag, 1 Woche, 30 Tage oder dauerhaft). Abgelaufene
Sperren gelten nicht mehr; in der Übersicht kann man Konten vorzeitig entsperren.

## Discord

Optional zwei Webhooks in `server.env` (nie ins Repository):

- `DISCORD_WEBHOOK_THEMES`: neue Einreichungen (mit Link ins Dashboard, ohne Bild), veröffentlichte Themes und geänderte Katalog-Einträge.
- `DISCORD_WEBHOOK_REPORTS`: neue Meldungen und entfernte Themes.

Erlaubt sind nur Adressen `https://discord.com/api/webhooks/…`. Die Nachrichten erwähnen niemanden.

## Anonyme Zahlen

`POST /api/stats` mit `{"theme": "<id>", "event": "download" | "fav" | "unfav", "client": "<32 Hexzeichen>"}`.
`client` ist eine zufällige Kennung der Installation (kein Konto); gespeichert wird nur ein
gekürzter Hash davon in `stats.json`. `GET /api/votes` liefert die Zahlen als
`"stats": {"<id>": [Downloads, Favoriten]}`. In der App abschaltbar.

## Automatische Prüfung

**Feste Regeln** (`tools/rules.py`) laufen ohne KI auf dem Server mit. Jede Einreichung zeigt „Regeln: passt“,
„unsicher“ oder „Problem“ mit Begründung, die Seite „Katalog“ prüft alle veröffentlichten Themes.
Ohne Server: `python tools/rules.py`.

**Bildprüfung** (`tools/worker.py`, freiwillig) läuft auf dem eigenen PC mit einer lokalen KI (Magnitude) und sucht
Hardware-Namen, Texte und Figuren, die im Bild stecken. Figuren bestimmt er in drei Versuchen mit
Gegenprobe; was er nicht kennt, meldet er als unsicher. Dazu vergleicht er die Bilder aller Themes und meldet Duplikate.

1. Auf dem PC: `python tools/worker.py --einrichten`. Das legt den Schlüssel in den Windows-Tresor und zeigt eine
   Zeile `WORKER_KEY=…`.
2. Diese Zeile in `server.env` eintragen und den Server neu starten.
3. Auf dem PC: `python tools/worker.py`. Erst kommen wartende Einreichungen dran, dann der Katalog.

Der Schlüssel erlaubt nur `/api/worker/next`, `/theme` und `/report`: Themes abholen und Berichte abgeben. Dashboard,
Freigabe und Kontodaten sind damit nicht erreichbar. Neuer Schlüssel: Schritt 1 und 2 wiederholen, der alte gilt
dann nicht mehr. Entscheiden muss immer ein Mensch.

Tests: `python server/test_app.py`
