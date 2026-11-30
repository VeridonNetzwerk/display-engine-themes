# SPDX-License-Identifier: GPL-3.0-or-later
"""Baut index.json aus meta/*.json und prüft dabei jedes Theme erneut.

    python tools/index.py           index.json schreiben
    python tools/index.py --check   nur prüfen (für Pull Requests), nichts schreiben

Fehlerhafte Einträge brechen mit Exit-Code 1 ab.
"""

import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import detheme  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "tools", "detheme-1.schema.json")
ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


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
        if hashlib.sha256(data).hexdigest() != e.get("sha256") or len(data) != e.get("size"):
            problems.append(f"{where}: sha256/size passen nicht zur Datei")
        r = detheme.check(data, SCHEMA)
        problems += [f"{e['file']}: {x}" for x in r.errors]
        themes.append(e)
    known = {f"{t['id']}.detheme" for t in themes}
    for d, ext in (("themes", ".detheme"), ("previews", ".png")):
        p = os.path.join(ROOT, d)
        for n in sorted(os.listdir(p)) if os.path.isdir(p) else []:
            if n == ".gitkeep":
                continue
            if not n.endswith(ext) or f"{n[: -len(ext)]}.detheme" not in known:
                problems.append(f"{d}/{n}: gehört zu keinem Eintrag in meta/")
    if problems:
        print("\n".join(problems))
        sys.exit(1)
    themes.sort(key=lambda t: (t.get("added", ""), t["id"]), reverse=True)
    index = {"format": 1, "themes": themes}
    text = json.dumps(index, indent=2, ensure_ascii=False) + "\n"
    if check_only:
        print(f"{len(themes)} Themes in Ordnung.")
        return
    with open(os.path.join(ROOT, "index.json"), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"index.json mit {len(themes)} Themes geschrieben.")


if __name__ == "__main__":
    main()
