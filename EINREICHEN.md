# Theme einreichen

Nur Themes für **Display Engine** (`.detheme`). Dateien für Hersteller-Apps werden abgelehnt.

## Was du brauchst

- Display Engine und ein Theme in deiner Bibliothek (selbst im Editor gebaut oder umgewandelt).
- Ein GitHub-Konto, das mindestens 7 Tage alt ist.
- Die Rechte an allem im Theme: Bilder, Videos, Töne und Schriften müssen von dir sein oder unter
  einer Lizenz stehen, die das Weitergeben erlaubt. **Bilder aus Anime, Filmen, Spielen oder
  von Herstellern gehören meist anderen** und dürfen dann nicht hochgeladen werden.

## Schritte

1. Display Engine → **Bibliothek** → Theme auswählen → rechts **„Auf „Entdecken“ teilen …“**.
   - Die ZIP-Datei landet in deinem Ordner „Downloads“, das Formular öffnet sich im Browser.
2. Formular ausfüllen:
   - **Name**, **Beschreibung** und **Stichwörter** erscheinen so in „Entdecken“.
   - **Lizenz**: wie andere das Theme nutzen dürfen. Im Zweifel `CC-BY-4.0`
     (Nutzung erlaubt, Name muss genannt werden).
   - **Theme-Datei**: die ZIP-Datei hineinziehen.
   - Beide Häkchen bei **Rechte** setzen.
3. Absenden. Nach etwa einer Minute antwortet der Bot im Issue:
   - **bestanden** → es gibt einen Pull Request; das Theme wird angesehen und freigegeben.
   - **noch nicht** → die Gründe stehen im Kommentar. Issue bearbeiten (z. B. neue Datei
     hineinziehen), dann wird automatisch neu geprüft.

## Ohne Display Engine einreichen

Eine `.detheme`-Datei ist ein ZIP-Archiv. Benenne sie in `.zip` um oder packe sie in eine ZIP-Datei.
Sie muss ein Vorschaubild `preview.png` enthalten; der Editor von Display Engine legt es beim
Speichern an.

## Ändern oder zurückziehen

- Neue Version: neues Issue mit derselben Beschreibung; schreib dazu, welches Theme sie ersetzt.
- Zurückziehen: Issue mit [„Theme melden“](../../issues/new?template=melden.yml), Grund „Anderes“.

---

*English: Use "Share on Discover" in the library, fill in the form, drag the ZIP file in and
submit. A bot checks the file within about a minute; after that a maintainer reviews and
publishes it. You need the rights to every image, video, sound and font in the theme.*
