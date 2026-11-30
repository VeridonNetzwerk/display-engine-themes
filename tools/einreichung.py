# SPDX-License-Identifier: GPL-3.0-or-later
"""Verarbeitet ein Einreichungs-Issue (Formular theme.yml).

Liest das Issue nur als Daten (Umgebungsvariablen), lädt die angehängte ZIP-Datei,
prüft sie mit detheme.py und legt bei Erfolg diese Dateien an:

    themes/<id>.detheme   previews/<id>.png   meta/<id>.json

Veröffentlicht wird nichts: Daraus macht der Workflow einen Pull Request, den die
Verwalterin oder der Verwalter des Repositorys ansieht und zusammenführt.

Ausgabe in $OUT_DIR: result.json, comment.md und bei Erfolg pr_body.md.
"""

import datetime
import io
import json
import os
import re
import sys
import unicodedata
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import detheme  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "tools", "detheme-1.schema.json")
MAX_DOWNLOAD = 30 * 1024 * 1024
MIN_ACCOUNT_DAYS = 7
MAX_OPEN = 3
ATTACHMENT = re.compile(r"https://github\.com/user-attachments/files/\d+/[A-Za-z0-9._%\-]+\.zip")
LICENSES = {"CC-BY-4.0", "CC-BY-SA-4.0", "CC0-1.0", "MIT", "GPL-3.0-or-later"}

FIELDS = {
    "titel": "Name des Themes",
    "autor": "Autor",
    "beschreibung": "Beschreibung",
    "stichwoerter": "Stichwörter",
    "lizenz": "Lizenz",
    "datei": "Theme-Datei",
}


def parse_form(body):
    """Abschnitte `### Überschrift` des Issue-Formulars → {feld: text}."""
    out = {}
    parts = re.split(r"^### +(.+?)\s*$", body or "", flags=re.M)
    for i in range(1, len(parts) - 1, 2):
        head, val = parts[i], parts[i + 1].strip()
        if val == "_No response_":
            val = ""
        for key, label in FIELDS.items():
            if head.startswith(label):
                out[key] = val
    return out


def clean(s, n):
    s = "".join(c for c in (s or "") if c == "\n" or not unicodedata.category(c).startswith("C"))
    return s.strip()[:n]


def md(s):
    """Fremden Text gefahrlos in Markdown zeigen (keine Erwähnungen, kein HTML)."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@", "@​")


def slug(s):
    s = s.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:48].strip("-") or "theme"


def api(path):
    req = urllib.request.Request(
        "https://api.github.com" + path,
        headers={
            "Authorization": "Bearer " + os.environ["GH_TOKEN"],
            "Accept": "application/vnd.github+json",
            "User-Agent": "display-engine-themes",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def download(url):
    req = urllib.request.Request(url, headers={"User-Agent": "display-engine-themes"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ValueError("Die Datei ist größer als 30 MB.")
    return data


def unwrap(data):
    """Die ZIP-Datei ist entweder selbst das Theme oder enthält genau eine .detheme-Datei."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("Der Anhang ist keine ZIP-Datei.")
    names = z.namelist()
    if "theme.json" in names:
        return data
    inner = [i for i in z.infolist() if i.filename.lower().endswith(".detheme") and not i.is_dir()]
    if len(inner) != 1:
        raise ValueError("In der ZIP-Datei liegt weder theme.json noch genau eine .detheme-Datei.")
    if inner[0].file_size > MAX_DOWNLOAD:
        raise ValueError("Die .detheme-Datei ist zu groß.")
    return z.read(inner[0])


def main():
    out_dir = os.environ["OUT_DIR"]
    number = int(os.environ["ISSUE_NUMBER"])
    login = os.environ["ISSUE_AUTHOR"]
    repo = os.environ["REPO"]
    owner = repo.split("/")[0]
    form = parse_form(os.environ.get("ISSUE_BODY", ""))
    errors, notes = [], []

    # --- Schutz vor Spam: neue Konten und viele offene Einreichungen ---
    if login.lower() != owner.lower():
        try:
            user = api(f"/users/{login}")
            created = datetime.datetime.fromisoformat(user["created_at"].replace("Z", "+00:00"))
            age = (datetime.datetime.now(datetime.timezone.utc) - created).days
            if age < MIN_ACCOUNT_DAYS:
                errors.append(f"Dein GitHub-Konto ist jünger als {MIN_ACCOUNT_DAYS} Tage. "
                              "Bitte reiche später noch einmal ein.")
            q = api(f"/search/issues?q=repo:{repo}+is:issue+is:open+label:einreichung+author:{login}")
            if q.get("total_count", 0) > MAX_OPEN:
                errors.append(f"Du hast schon mehr als {MAX_OPEN} offene Einreichungen. "
                              "Warte bitte, bis sie angesehen wurden.")
        except Exception as e:  # noqa: BLE001
            notes.append(f"Konto konnte nicht geprüft werden ({type(e).__name__}).")

    title = clean(form.get("titel"), 80)
    author = clean(form.get("autor"), 60) or login
    desc = clean(form.get("beschreibung"), 1000)
    tags = [clean(t, 30) for t in re.split(r"[,;]", form.get("stichwoerter", "")) if t.strip()][:12]
    lic = clean(form.get("lizenz"), 60)
    if not title:
        errors.append("Der Name des Themes fehlt.")
    if lic not in LICENSES:
        errors.append("Bitte wähle eine der angebotenen Lizenzen.")

    urls = ATTACHMENT.findall(form.get("datei", ""))
    data = None
    if len(urls) != 1:
        errors.append("Hänge genau eine ZIP-Datei an (in das Feld „Theme-Datei“ ziehen).")
    elif not errors:
        try:
            data = unwrap(download(urls[0]))
        except Exception as e:  # noqa: BLE001
            errors.append(f"Der Anhang ließ sich nicht laden: {e}")

    r = None
    if data is not None:
        r = detheme.check(data, SCHEMA)
        errors += r.errors
        notes += r.notes

    result = {"ok": not errors}
    if errors:
        text = ["**Die Einreichung kann so noch nicht aufgenommen werden.**", ""]
        text += [f"- {md(e)}" for e in errors]
        text += ["", "Bearbeite das Issue (Datei neu anhängen oder Angaben ändern), "
                 "dann wird automatisch neu geprüft."]
        write(out_dir, "comment.md", "\n".join(text))
        write(out_dir, "result.json", json.dumps(result))
        return

    # --- Dateien anlegen ---
    with open(os.path.join(ROOT, "index.json"), encoding="utf-8") as f:
        taken = {t["id"] for t in json.load(f).get("themes", [])}
    for name in os.listdir(os.path.join(ROOT, "meta")) if os.path.isdir(os.path.join(ROOT, "meta")) else []:
        taken.add(name.rsplit(".", 1)[0])
    tid = slug(title)
    if tid in taken:
        tid = f"{tid}-{number}"
    meta = r.theme.get("meta") or {}
    canvas = r.theme.get("canvas") or {}
    entry = {
        "id": tid,
        "title": title,
        "author": author,
        "description": desc,
        "display": meta.get("display", "") if isinstance(meta.get("display"), str) else "",
        "width": canvas.get("width", 0),
        "height": canvas.get("height", 0),
        "tags": tags,
        "file": f"themes/{tid}.detheme",
        "preview": f"previews/{tid}.png",
        "size": r.size,
        "sha256": r.sha256,
        "license": lic,
        "added": datetime.date.today().isoformat(),
        "submitted_by": login,
        "issue": number,
    }
    for d in ("themes", "previews", "meta"):
        os.makedirs(os.path.join(ROOT, d), exist_ok=True)
    with open(os.path.join(ROOT, entry["file"]), "wb") as f:
        f.write(data)
    with open(os.path.join(ROOT, entry["preview"]), "wb") as f:
        f.write(r.preview)
    write(ROOT, f"meta/{tid}.json", json.dumps(entry, indent=2, ensure_ascii=False) + "\n")

    branch = f"einreichung/{number}"
    raw = f"https://raw.githubusercontent.com/{repo}/{branch}/previews/{tid}.png"
    body = [
        f"Einreichung aus #{number} von @​{md(login)}. Automatische Prüfung: **bestanden**.",
        "",
        f"![Vorschau]({raw})",
        "",
        "| | |", "|---|---|",
        f"| Name | {md(title)} |",
        f"| Autor | {md(author)} |",
        f"| Für Display | {md(entry['display'] or 'beliebig')} ({entry['width']}×{entry['height']}) |",
        f"| Lizenz | {md(lic)} |",
        f"| Größe | {r.size // 1024} KB |",
        f"| SHA-256 | `{r.sha256}` |",
        "",
        md(desc) or "_keine Beschreibung_",
        "",
    ]
    if notes:
        body += ["Hinweise:", ""] + [f"- {md(n)}" for n in notes] + [""]
    body += [
        "**Vor dem Zusammenführen ansehen:** Vorschau, Bilder und Videos im Theme "
        "(Ordner `assets/`), Name und Beschreibung. Zusammenführen veröffentlicht das Theme "
        "in „Entdecken“.",
        "",
        f"Closes #{number}",
    ]
    write(out_dir, "pr_body.md", "\n".join(body))
    write(out_dir, "comment.md",
          f"**Automatische Prüfung bestanden.** Das Theme heißt in der Sammlung `{tid}`. "
          "Es wird jetzt von Hand angesehen und erscheint nach der Freigabe in „Entdecken“.")
    result.update({"id": tid, "branch": branch, "title": title})
    write(out_dir, "result.json", json.dumps(result))


def write(d, name, text):
    p = os.path.join(d, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


if __name__ == "__main__":
    main()
