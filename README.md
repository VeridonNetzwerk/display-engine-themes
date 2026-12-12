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
Wallpaper Engine. To share your own theme, select it in the library and click "Share on Discover";
you sign in with GitHub, and every theme is reviewed by hand before it is published.*

## Themes nutzen

In Display Engine den Reiter **Entdecken** öffnen, Theme auswählen, **Herunterladen**. Fertig,
es liegt danach in der Bibliothek. Kostenlos, ohne Konto.

## Eigenes Theme teilen

1. In Display Engine das Theme in der **Bibliothek** auswählen und rechts
   **„Auf „Entdecken“ teilen …“** klicken.
2. Beim ersten Mal **mit GitHub anmelden**: Das Programm zeigt einen Code, den du auf
   github.com bestätigst. Display Engine liest dabei nur deinen öffentlichen Namen, es bekommt
   keinen Zugriff auf deine Repositorys.
3. Name, Beschreibung und Stichwörter eintragen, bestätigen, dass du die Rechte hast,
   **Hochladen**. Den Stand siehst du danach im selben Fenster unter „Deine Einreichungen“.

Ausführlich: [EINREICHEN.md](EINREICHEN.md).

## Wie die Sammlung sauber bleibt

Öffentlich wird nichts automatisch. Jede Einreichung durchläuft zwei Stufen.

1. **Automatische Prüfung** beim Hochladen ([`server/`](server), [`tools/detheme.py`](tools/detheme.py)):
   - nur `theme.json`, `preview.png` und Dateien unter `assets/`, keine Pfade nach außen;
   - nur Bilder, Schriften, Videos und Töne, und jede Datei muss **nach ihrem Inhalt** zu ihrer
     Endung passen (eine umbenannte `.exe` fällt auf);
   - Grenzen gegen übergroße Dateien und ZIP-Bomben, `theme.json` gegen das
     [JSON-Schema](tools/detheme-1.schema.json);
   - Schutz vor Spam: Anmeldung mit GitHub, Konto mindestens 7 Tage alt, höchstens 3 Themes je
     Konto gleichzeitig in Prüfung, höchstens 10 am Tag; gesperrte Konten können nichts mehr
     hochladen.
2. **Freigabe von Hand:** Die Verwaltung sieht sich im Dashboard des Servers Vorschau, jedes
   Bild, Video und jeden Ton sowie alle Texte an und gibt frei, lehnt mit Begründung ab oder
   sperrt das Konto. Erst nach der Freigabe schreibt der Server das Theme in dieses Repository,
   und es steht in „Entdecken“.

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
tools/                Prüfung (detheme.py) und Liste (index.py)
server/               Annahme der Einreichungen und Prüf-Dashboard, siehe server/README.md
```

Format der Liste: [docs/formats/store.md](https://github.com/VeridonNetzwerk/display-engine/blob/main/docs/formats/store.md)
im Display-Engine-Repository.

## Lizenzen

Alle Themes stehen unter derselben Lizenz: **CC BY 4.0**
([in einfachen Worten](https://creativecommons.org/licenses/by/4.0/deed.de)). Jeder darf ein Theme
kostenlos benutzen, verändern und weitergeben, solange der Urheber genannt wird. Eine Lizenz für
alle, damit niemand Lizenzen vergleichen muss.

Umgewandelte Themes (z. B. aus TURZX) tragen zusätzlich `ported_from` (Herkunftsformat) und
`original_author` (ursprünglicher Urheber) in `meta/<id>.json` und `index.json`. Beim Einreichen
bestätigt man, dass man das Original selbst gemacht hat oder dessen Urheber das Teilen erlaubt.
Forks (eigene Versionen eines Themes aus „Entdecken“) tragen `fork_of` (`id`, `title`, `author`
des Vorbilds); der Server nimmt Titel und Urheber aus „Entdecken“, nicht aus dem Theme. Die Werkzeuge in `tools/` und `server/` stehen unter GPL-3.0-or-later.
