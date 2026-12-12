# SPDX-License-Identifier: GPL-3.0-or-later
"""Begriffsgruppen für „Entdecken“ (terms.json): dieselbe Sache in mehreren Sprachen und
Schreibweisen („Dunkelblau“, „dark blue“, „navy“).

Format::

    {"format": 1, "groups": [
        {"id": "darkblue", "names": {"de": "Dunkelblau", "en": "Dark blue"}, "aliases": ["navy"]}
    ]}

Antworten und Stichwörter der Themes bleiben, wie sie getippt wurden. Display Engine ordnet
sie über diese Gruppen zu (Suche in allen Sprachen, Anzeige in der eigenen Sprache, Filter
zählen zusammen). Die Gruppen stehen in index.json unter „terms“.
"""

import json
import os
import re
import unicodedata

# Sprachen wie in Display Engine (crates/de-ui/lang).
LANGS = ["de", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt-BR", "ru", "tr", "zh-CN", "zh-TW"]
LANG_NAMES = {"de": "Deutsch", "en": "Englisch", "es": "Spanisch", "fr": "Französisch", "it": "Italienisch",
              "ja": "Japanisch", "ko": "Koreanisch", "nl": "Niederländisch", "pl": "Polnisch",
              "pt-BR": "Portugiesisch (BR)", "ru": "Russisch", "tr": "Türkisch",
              "zh-CN": "Chinesisch (vereinfacht)", "zh-TW": "Chinesisch (traditionell)"}
ID = re.compile(r"^[a-z0-9-]{1,64}$")
MAX_GROUPS = 5000
MAX_ALIASES = 40
MAX_LEN = 60


def fold(s):
    """Vergleichsschlüssel wie in Display Engine (fold_key): ohne Groß/klein, Akzente, Leer- und
    Satzzeichen; ä → ae usw."""
    s = (s or "").lower().replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    s = s.replace("æ", "ae").replace("ø", "oe").replace("œ", "oe")
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if c.isalnum())


def text(s):
    s = "".join(c for c in str(s or "") if not unicodedata.category(c).startswith("C"))
    return " ".join(s.split())[:MAX_LEN]


def make_id(s, taken=()):
    base = re.sub(r"[^a-z0-9]+", "-", fold_ascii(s)).strip("-")[:40] or "begriff"
    i, out = 2, base
    while out in taken:
        out = f"{base}-{i}"
        i += 1
    return out


def fold_ascii(s):
    s = (s or "").lower().replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def clean(groups):
    """Gültige Gruppen: bekannte Sprachen, kurze Texte, jede Schreibweise nur in einer Gruppe.
    Gibt (Gruppen, Probleme)."""
    out, problems, owner, ids = [], [], {}, set()
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, dict):
            continue
        gid = str(g.get("id", ""))
        if not ID.match(gid) or gid in ids:
            problems.append(f"Kennung ungültig oder doppelt: {gid!r}")
            continue
        names = {k: text(v) for k, v in (g.get("names") or {}).items() if k in LANGS and text(v)}
        aliases, seen = [], {fold(v) for v in names.values()}
        for a in g.get("aliases") or []:
            a = text(a)
            if a and fold(a) and fold(a) not in seen:
                seen.add(fold(a))
                aliases.append(a)
        if not names and not aliases:
            continue
        for k in seen:
            if not k:
                continue
            if k in owner:
                problems.append(f"„{k}“ steht in „{owner[k]}“ und „{gid}“")
            owner.setdefault(k, gid)
        ids.add(gid)
        out.append({"id": gid, "names": {k: names[k] for k in LANGS if k in names}, "aliases": aliases[:MAX_ALIASES]})
    return out[:MAX_GROUPS], problems


def load(root):
    """Gruppen aus <root>/terms.json (fehlt die Datei: keine)."""
    p = os.path.join(root, "terms.json")
    if not os.path.isfile(p):
        return []
    with open(p, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("format") != 1:
        raise ValueError("terms.json: unbekanntes Format")
    return data.get("groups", [])


def dump(groups):
    return (json.dumps({"format": 1, "groups": groups}, indent=2, ensure_ascii=False) + "\n").encode()
