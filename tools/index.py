# SPDX-License-Identifier: GPL-3.0-or-later
"""Baut index.json aus meta/*.json und prüft dabei jedes Theme erneut.

    python tools/index.py           index.json schreiben (und kleine Vorschaubilder)
    python tools/index.py --check   nur prüfen (für Pull Requests), nichts schreiben

Zu jedem Vorschaubild entstehen verkleinerte JPEGs in previews/sized/<id>-<Breite>.jpg (Breiten
in SIZES, nur kleiner als das Original). Display Engine lädt davon nur die Größe, die es gerade
braucht. Dafür ist Pillow nötig.

Fehlerhafte Einträge brechen mit Exit-Code 1 ab.
"""

import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import detheme  # noqa: E402
import terms as terms_mod  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "tools", "detheme-1.schema.json")
ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SIZES = (320, 640, 1280)
SIZED = os.path.join(ROOT, "previews", "sized")


def sized_previews(tid, png_path, write):
    """Verkleinerte Fassungen eines Vorschaubilds. Gibt (Breite, Höhe) des Originals und
    {Breite: Pfad} zurück; mit write werden fehlende Dateien erzeugt."""
    from PIL import Image  # nur hier gebraucht

    with Image.open(png_path) as img:
        w, h = img.size
        out = {}
        for sw in SIZES:
            if sw >= w:
                break
            rel = f"previews/sized/{tid}-{sw}.jpg"
            out[str(sw)] = rel
            path = os.path.join(ROOT, rel)
            if write and not os.path.exists(path):
                os.makedirs(SIZED, exist_ok=True)
                rgba = img.convert("RGBA")
                flat = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
                flat.alpha_composite(rgba)
                sh = max(1, round(h * sw / w))
                flat.convert("RGB").resize((sw, sh), Image.LANCZOS).save(
                    path, "JPEG", quality=85, optimize=True)
    return [w, h], out


def main():
    check_only = "--check" in sys.argv
    meta_dir = os.path.join(ROOT, "meta")
    themes, problems = [], []
    names = sorted(os.listdir(meta_dir)) if os.path.isdir(meta_dir) else []
    for name in names:
        if not name.endswith(".json"):
            continue
        with open(os.path.join(meta_dir, name), encoding="utf-8") as f:
            e = json.load(f)
        tid = e.get("id", "")
        where = f"meta/{name}"
        if not ID.match(tid) or name != f"{tid}.json":
            problems.append(f"{where}: id passt nicht zum Dateinamen")
            continue
        if e.get("file") != f"themes/{tid}.detheme" or e.get("preview") != f"previews/{tid}.png":
            problems.append(f"{where}: file/preview müssen themes/{tid}.detheme und previews/{tid}.png sein")
            continue
        try:
            with open(os.path.join(ROOT, e["file"]), "rb") as f:
                data = f.read()
        except OSError:
            problems.append(f"{where}: {e['file']} fehlt")
            continue
        if not os.path.exists(os.path.join(ROOT, e["preview"])):
            problems.append(f"{where}: {e['preview']} fehlt")
        else:
            try:
                e["preview_size"], e["sized"] = sized_previews(
                    tid, os.path.join(ROOT, e["preview"]), not check_only)
            except (OSError, ValueError) as x:
                problems.append(f"{where}: Vorschaubild unlesbar ({x})")
        if "anim" in e and (e["anim"] != f"previews/{tid}.gif"
                            or not os.path.exists(os.path.join(ROOT, e["anim"]))):
            problems.append(f"{where}: anim muss previews/{tid}.gif sein und existieren")
        if hashlib.sha256(data).hexdigest() != e.get("sha256") or len(data) != e.get("size"):
            problems.append(f"{where}: sha256/size passen nicht zur Datei")
        r = detheme.check(data, SCHEMA)
        problems += [f"{e['file']}: {x}" for x in r.errors]
        themes.append(e)
    known = {f"{t['id']}.detheme" for t in themes}
    for d, exts in (("themes", (".detheme",)), ("previews", (".png", ".gif"))):
        p = os.path.join(ROOT, d)
        for n in sorted(os.listdir(p)) if os.path.isdir(p) else []:
            if n in (".gitkeep", "sized"):
                continue
            ext = next((x for x in exts if n.endswith(x)), None)
            if ext is None or f"{n[: -len(ext)]}.detheme" not in known:
                problems.append(f"{d}/{n}: gehört zu keinem Eintrag in meta/")
    if problems:
        print("\n".join(problems))
        sys.exit(1)
    # Kleine Vorschaubilder entfernter Themes löschen.
    wanted = {os.path.basename(p) for t in themes for p in t.get("sized", {}).values()}
    if not check_only and os.path.isdir(SIZED):
        for n in os.listdir(SIZED):
            if n not in wanted:
                os.remove(os.path.join(SIZED, n))
    themes.sort(key=lambda t: (t.get("added", ""), t["id"]), reverse=True)
    # Begriffsgruppen (terms.json): Fehler darin halten den Katalog nicht auf.
    try:
        groups, bad = terms_mod.clean(terms_mod.load(ROOT))
    except (OSError, ValueError) as e:
        groups, bad = [], [str(e)]
    for b in bad:
        print("terms.json:", b)
    index = {"format": 1, "themes": themes}
    if groups:
        index["terms"] = groups
    text = json.dumps(index, indent=2, ensure_ascii=False) + "\n"
    if check_only:
        print(f"{len(themes)} Themes in Ordnung.")
        return
    with open(os.path.join(ROOT, "index.json"), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"index.json mit {len(themes)} Themes geschrieben.")


if __name__ == "__main__":
    main()
