# Display Engine Themes

**Themes ausschließlich für [Display Engine](https://github.com/VeridonNetzwerk/display-engine)**,
das freie Programm für kleine USB-PC-Displays. Diese Sammlung erscheint in Display Engine im
Reiter **„Entdecken“**.

> Die Dateien hier sind `.detheme`-Pakete. Sie funktionieren **nur in Display Engine**, nicht in
> den Apps der Display-Hersteller (TURZX, Turing, WeAct, Thermalright …) und nicht in Wallpaper
> Engine. Themes aus Hersteller-Apps lassen sich in Display Engine über den Reiter „Konverter“
> umwandeln; hier liegen nur die fertigen Display-Engine-Themes.

*English: Themes for [Display Engine](https://github.com/VeridonNetzwerk/display-engine) only.
They appear in the app's "Discover" tab. The `.detheme` files do not work in vendor apps or in
Wallpaper Engine.*

## Themes nutzen

In Display Engine den Reiter **Entdecken** öffnen, Theme auswählen, **Herunterladen**. Fertig,
es liegt danach in der Bibliothek. Kostenlos, ohne Konto.

## Eigenes Theme teilen

1. In Display Engine das Theme in der **Bibliothek** auswählen und rechts
   **„Auf „Entdecken“ teilen …“** klicken. Das Programm speichert eine ZIP-Datei mit
   Vorschaubild in „Downloads“ und öffnet das Formular.
2. Im Formular Name, Beschreibung und Lizenz eintragen und die ZIP-Datei in das Feld
   **Theme-Datei** ziehen (GitHub erlaubt höchstens 25 MB). Du brauchst dafür ein GitHub-Konto.
3. Absenden. Alles Weitere passiert hier im Issue.

Ausführlich: [EINREICHEN.md](EINREICHEN.md).

## Wie die Sammlung sauber bleibt

Jede Einreichung durchläuft zwei Stufen. Öffentlich wird nichts automatisch.

1. **Automatische Prüfung** (GitHub Actions, [`tools/`](tools)):
   - nur `theme.json`, `preview.png` und Dateien unter `assets/`, keine Pfade nach außen;
   - nur Bilder, Schriften, Videos und Töne, und jede Datei muss **nach ihrem Inhalt** zu ihrer
     Endung passen (eine umbenannte `.exe` fällt auf);
   - Grenzen gegen übergroße Dateien und ZIP-Bomben, `theme.json` gegen das
     [JSON-Schema](tools/detheme-1.schema.json);
   - Schutz vor Spam: GitHub-Konto mindestens 7 Tage alt, höchstens 3 offene Einreichungen
     je Konto.

   Besteht die Datei, legt der Bot einen **Pull Request** mit Vorschaubild an. Wenn nicht,
   schreibt er die Gründe ins Issue; nach dem Bearbeiten wird neu geprüft.
2. **Freigabe von Hand:** Die Verwaltung sieht sich Vorschau, Bilder und Videos an und führt den
   Pull Request zusammen. Erst dann steht das Theme in „Entdecken“.

Themes sind reine Daten: Display Engine führt aus einem Theme nie Code aus und prüft jede
heruntergeladene Datei noch einmal (SHA-256-Prüfsumme und dieselbe Prüfung wie beim Öffnen einer
Datei).

**Etwas gefunden, das hier nicht hingehört?** →
[Theme melden](../../issues/new?template=melden.yml). Entfernt wird ein Theme, indem seine Dateien
gelöscht werden; die Liste baut sich danach selbst neu.

## Aufbau

```
index.json            Liste für „Entdecken“ (wird automatisch gebaut, nicht von Hand ändern)
meta/<id>.json        Angaben zu einem Theme
themes/<id>.detheme   das Theme
previews/<id>.png     Vorschaubild
tools/                Prüfung (detheme.py), Einreichung (einreichung.py), Liste (index.py)
```

Format der Liste: [docs/formats/store.md](https://github.com/VeridonNetzwerk/display-engine/blob/main/docs/formats/store.md)
im Display-Engine-Repository.

## Lizenzen

Jedes Theme steht unter der Lizenz, die beim Einreichen gewählt wurde (Feld `license` in
`meta/<id>.json` und `index.json`). Die Werkzeuge in `tools/` stehen unter GPL-3.0-or-later.
