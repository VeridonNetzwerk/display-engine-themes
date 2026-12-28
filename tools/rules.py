# SPDX-License-Identifier: GPL-3.0-or-later
"""Fixed check rules for themes, without AI: notes for manual checking.

`check(data, entry)` takes the bytes of a .detheme file and the associated details and returns a
list of findings: ``{"level": "problem" | "unsure", "code": …, "text": …}``. Nothing is decided
by it. Text baked into images is not visible to these rules.

    python tools/rules.py             check all published themes
    python tools/rules.py <ID>…       only these
"""

import io
import json
import os
import re
import sys
import unicodedata
import zipfile

PROBLEM, UNSURE = "problem", "unsure"
MAX_THEME_JSON = 2 * 1024 * 1024

# Questions per category, as QUESTIONS in Display Engine (store.rs) and server/app.py.
QUESTIONS = {"gaming": ["game", "character"], "anime": ["anime", "character"],
             "scifi": ["franchise", "character"], "monitor": ["hardware"], "minimal": ["style"],
             "nature": ["motif"], "vehicles": ["brand", "model"], "abstract": ["style"],
             "film": ["franchise", "character"], "music": ["artist"], "seasonal": ["occasion"],
             "other": ["subject"]}
LABELS = {"language": "Sprache", "game": "Spiel", "anime": "Anime", "character": "Figur / Objekt", "franchise": "Reihe",
          "hardware": "Hardware", "style": "Stil", "motif": "Motiv", "brand": "Marke", "model": "Modell",
          "subject": "Thema", "artist": "Künstler", "occasion": "Anlass"}

# Placeholders known to the Display Engine (render.rs, system_texts).
TOKENS = {"cpu.name", "gpu.name", "mem.name", "weather.text", "weather.condition", "weather.place",
          "media.title", "media.artist", "media.album", "media.position", "media.duration", "mic.state"}

# A specific model: this only applies to the creator's PC.
MODEL = re.compile(
    r"\b(ryzen\s*(threadripper|\d)|threadripper|core\s*(ultra|i\d)|i[3579][\s-]*\d{4,5}|r[3579][\s-]*\d{4}"
    r"|(rtx|gtx|rx|arc)\s*[ab]?\d{3,4}|radeon\s*\w*\s*\d{3,4}|geforce\s*\w*\s*\d{3,4}|xeon\s*\w*\d"
    r"|\d{4,5}(x3d|kf?|ti)\b|ddr\d[\s-]*\d{3,5}|\d+\s*[gt]b?\s*(ddr\d|ram|hdd|ssd|nvme)"
    r"|(ddr\d|ram|hdd|ssd|nvme|vengeance|fury)\s*\d+\s*[gt]b?\b)", re.I)
# Manufacturer or memory module without model, or a bare memory size.
BRAND = re.compile(r"\b(kingston|corsair|vengeance|hyperx|g\.?skill|crucial|gigabyte|sapphire|powercolor|zotac|palit|xfx"
                   r"|ddr[345]|samsung|geforce|radeon|ryzen)\b|^\W*\d{1,3}\s*[gt]b?$", re.I)
FILL_IN = re.compile(r"\b(your|dein)\b.*\b(cpu|gpu|ram|model|name)\b|^(cpu|gpu|ram)[\s_-]*(name|model|modell)$|lorem ipsum", re.I)
FIXED_TIME = re.compile(r"^\s*(\d{1,2}:\d{2}(:\d{2})?|\d{1,4}[./-]\d{1,2}[./-]\d{1,4})\s*$")
FIXED_VALUE = re.compile(r"^\s*(?!0\D)\d+([.,]\d+)?\s*(%|°\s*[CF]?|[MG]Hz|RPM|U/min|FPS|W|[KMG]B/s)\s*$", re.I)
# Abbreviations, units and names that are the same in every language.
NEUTRAL = set("""cpu gpu ram vram gram hdd ssd nvme rom lan wlan wifi eth net internet usb pc fps rpm mhz ghz hz mb gb tb kb kbs mbs gbs
w v c f k m g r s h ms max min ok ddr ddr4 ddr5 rtx gtx rx amd intel nvidia ryzen geforce radeon rog msi asus nzxt lian li turzx turing
cyberpunk dl ul dn no temp info system radio volt watt mark ii iii iv vi vii viii x""".split())
GERMAN = set("""und der die das mit für auf ist ein eine nicht auslastung temperatur lüfter speicher takt leistung lautstärke netzwerk
festplatte uhrzeit datum wetter herunterladen hochladen frei belegt spannung drehzahl""".split())
OTHER_LATIN = {"Italienisch": set("ventola uso temperatura potenza orologio consumo".split()),
               "Portugiesisch": set("armazenamento hora disco velocidade memória placa".split()),
               "Spanisch": set("ventilador reloj memoria potencia fecha carga".split()),
               "Französisch": set("mémoire ventilateur horloge puissance réseau heure".split())}
LANG_TAGS = {"english", "englisch", "german", "deutsch", "chinese", "chinesisch", "japanese", "japanisch", "korean", "koreanisch",
             "russian", "russisch", "spanish", "spanisch", "french", "französisch", "italian", "italienisch", "portuguese",
             "portugiesisch", "polish", "polnisch", "turkish", "türkisch", "dutch", "niederländisch"}
# Fonts that you normally may not redistribute (Windows, Apple, manufacturer, purchased fonts).
FONTS = re.compile(r"arial|segoe|calibri|consola|cambria|verdana|tahoma|georgia|impact|times new|yahei|msyh|simhei|simsun|meiryo"
                   r"|helvetica|san francisco|sf ?pro|sf ?compact|myriad|futura|frutiger|univers|din ?pro|gotham|proxima|nvidia"
                   r"|geforce|rog ?fonts|tw cen|bahnschrift|bank gothic|eurostile|avenir", re.I)


def fold(s):
    return "".join(c for c in unicodedata.normalize("NFKD", str(s).lower()) if c.isalnum())


def finding(level, code, text):
    return {"level": level, "code": code, "text": text}


def _quote(items, n=4):
    items = list(dict.fromkeys(" ".join(x.split())[:60] for x in items))
    return ", ".join(f"„{x}“" for x in items[:n]) + (f" und {len(items) - n} weitere" if len(items) > n else "")


def font_family(data):
    """Surname from the name table of a TTF/OTF file ("" on errors)."""
    try:
        for i in range(int.from_bytes(data[4:6], "big")):
            rec = data[12 + i * 16:28 + i * 16]
            if rec[:4] != b"name":
                continue
            t = data[int.from_bytes(rec[8:12], "big"):][:int.from_bytes(rec[12:16], "big")]
            base = int.from_bytes(t[4:6], "big")
            for k in range(int.from_bytes(t[2:4], "big")):
                r = t[6 + k * 12:18 + k * 12]
                plat, name, ln, off = (int.from_bytes(r[a:a + 2], "big") for a in (0, 6, 8, 10))
                if name == 1:
                    raw = t[base + off:base + off + ln]
                    return raw.decode("utf-16-be" if plat in (0, 3) else "latin-1", "ignore")
    except (IndexError, ValueError):
        pass
    return ""


def script_of(texts):
    """Script that is not Latin: language or ""."""
    s = "".join(texts)
    # Japanese mixes many kana among the characters. One or two single ones are usually misread.
    kana, han = len(re.findall("[\u3040-\u30ff]", s)), len(re.findall("[\u4e00-\u9fff]", s))
    if kana and kana * 3 >= han:
        return "Japanisch"
    if re.search("[\uac00-\ud7af]", s):
        return "Koreanisch"
    if re.search("[\u4e00-\u9fff]", s):
        return "Chinesisch"
    if re.search("[\u0400-\u04ff]", s):
        return "Russisch"
    return ""


def language(texts):
    """Language of fixed texts: ("", words) without a distinct language."""
    other = script_of(texts)
    if other:
        return other, []
    words = [w for t in texts for w in re.findall(r"[^\W\d_]{2,}", re.sub(r"\{[^}]*\}", " ", t).lower())]
    words = [w for w in words if w not in NEUTRAL]
    if any(w in GERMAN for w in words):
        return "Deutsch", words
    for lang, known in OTHER_LATIN.items():
        if sum(w in known for w in set(words)) >= 2:
            return lang, words
    return ("Englisch" if words else ""), words


# Key of the field "language" (as LANGUAGES in store.rs); "none": no fixed text.
LANG_NAMES = {"none": "Keine", "en": "Englisch", "de": "Deutsch", "ja": "Japanisch", "zh": "Chinesisch",
              "ko": "Koreanisch", "ru": "Russisch", "es": "Spanisch", "fr": "Französisch", "it": "Italienisch",
              "pt": "Portugiesisch", "pl": "Polnisch", "tr": "Türkisch", "nl": "Niederländisch"}


def language_key(x):
    """"English", "en", "None" → key, otherwise the text."""
    f = fold(x)
    english = {"english": "en", "german": "de", "japanese": "ja", "chinese": "zh", "korean": "ko", "russian": "ru",
               "spanish": "es", "french": "fr", "italian": "it", "portuguese": "pt", "polish": "pl",
               "turkish": "tr", "dutch": "nl", "none": "none"}
    return next((k for k, v in LANG_NAMES.items() if f in (fold(k), fold(v))), english.get(f, x))


def static_language(theme, extra=()):
    """Language of the fixed texts of a theme (including `extra`, e.g. from images) as key.
    Time and date don't count: the program displays them in the user's language."""
    texts = [str(l.get("text", "")) for l in (theme.get("layers") or [])
             if isinstance(l, dict) and l.get("type") == "text"]
    return language_key(language(texts + list(extra))[0] or "none")


def _box(layer, canvas):
    """Approximate occupied area of a text in pixels, or None."""
    r, st = layer.get("rect"), layer.get("style")
    if not isinstance(r, dict) or not isinstance(st, dict):
        return None
    w, h = canvas["width"], canvas["height"]
    size = st.get("size", 0) * h
    n = {"text": len(str(layer.get("text", "")).strip()), "clock": 5, "sensor": 2}.get(layer.get("type"), 0)
    if "{" in str(layer.get("text", "")) or not n or not size:
        return None
    tw = n * size * 0.42
    x, y, bw = r["x"] * w, r["y"] * h, r["w"] * w
    x += {"center": (bw - tw) / 2, "right": bw - tw}.get(st.get("align"), 0)
    return x, y, x + tw, y + min(size * 0.7, max(r["h"] * h, 1))


def layout(layers, canvas):
    out, boxes = [], []
    outside = []
    for i, l in enumerate(layers):
        r = l.get("rect") or {}
        x, y, w, h = (r.get(k, 0) for k in "xywh")
        if x >= 1 or y >= 1 or x + w <= 0 or y + h <= 0:
            outside.append(l.get("text") or l.get("sensor") or l.get("type", ""))
        b = _box(l, canvas)
        if b:
            boxes.append((i, l, b))
    if outside:
        out.append(finding(PROBLEM, "outside", f"Liegt ganz außerhalb des Bildes: {_quote(outside)}"))
    hits = []
    for a in range(len(boxes)):
        for b in range(a + 1, len(boxes)):
            (_, la, p), (_, lb, q) = boxes[a], boxes[b]
            na, nb = (str(l.get("text") or l.get("sensor") or "Uhr").strip() for l in (la, lb))
            # The same text twice is a shadow; sentence and unit symbols may be close together.
            if na == nb or min(len(fold(na)), len(fold(nb))) < 2:
                continue
            iw, ih = min(p[2], q[2]) - max(p[0], q[0]), min(p[3], q[3]) - max(p[1], q[1])
            small = min((p[2] - p[0]) * (p[3] - p[1]), (q[2] - q[0]) * (q[3] - q[1]))
            if iw > 0 and ih > 0 and small > 0 and iw * ih > 0.6 * small:
                hits.append(f"{na} / {nb}")
    if hits:
        out.append(finding(UNSURE, "overlap", f"Texte liegen vermutlich übereinander: {_quote(hits, 3)}"))
    return out


def check_entry(entry):
    """Rules for the entries: categories, answers, description."""
    out = []
    cats = entry.get("categories") or [c for c in [entry.get("category")] if c]
    details = {k: v for k, v in (entry.get("details") or {}).items() if isinstance(v, str) and v.strip()}
    if not cats:
        out.append(finding(PROBLEM, "category", "Keine Kategorie gewählt."))
    allowed = {q for c in cats for q in QUESTIONS.get(c, [])} | {"color", "accent", "language"}
    wrong = [LABELS.get(k, k) for k in details if k not in allowed]
    if cats and wrong:
        out.append(finding(PROBLEM, "field", f"Felder, die es in dieser Kategorie nicht gibt: {', '.join(wrong)}"))
    if any(fold(x) in ("none", "keine", "unknown", "unbekannt", "na") for k in details if k not in ("accent", "language") for x in details[k].split(",")):
        out.append(finding(PROBLEM, "empty", "Ein Feld enthält „none“ oder „unknown“ statt einer Angabe."))
    for c, k in (("gaming", "game"), ("anime", "anime"), ("film", "franchise")):
        if c in cats and k not in details and "character" not in details:
            out.append(finding(UNSURE, "missing", f"{LABELS[k]} fehlt (oder die Figur)."))
    desc = (entry.get("description") or "").strip()
    if len(desc) < 15:
        out.append(finding(UNSURE, "description", "Beschreibung fehlt oder ist sehr kurz."))
    elif script_of([desc]) or len({w for w in re.findall(r"\w+", desc.lower())} & GERMAN) >= 3:
        out.append(finding(UNSURE, "description", "Beschreibung ist nicht auf Englisch."))
    if entry.get("ported_from") and fold(entry.get("original_author", "")) in ("", "unknown", "unbekannt", "none"):
        out.append(finding(PROBLEM, "author", "Umgewandeltes Theme ohne echten Original-Urheber."))
    return out


def check_theme(theme, entry, fonts=()):
    """Rules for theme.json. `fonts`: (filename, family) of the bundled fonts."""
    out = []
    canvas = theme.get("canvas") or {}
    layers = [l for l in theme.get("layers") or [] if isinstance(l, dict)]
    texts = [str(l["text"]) for l in layers if l.get("type") == "text" and str(l.get("text", "")).strip()]
    shown = texts + [str(l[k]) for l in layers for k in ("prefix", "suffix") if isinstance(l.get(k), str)]
    model = [t for t in shown if MODEL.search(t)]
    if model:
        out.append(finding(PROBLEM, "hardware", f"Feste Hardware des Erstellers: {_quote(model)}. "
                                                "Besser {cpu.name}, {gpu.name} oder {mem.name}."))
    brand = [t for t in shown if t not in model and BRAND.search(t)]
    if brand:
        out.append(finding(UNSURE, "brand", f"Vielleicht feste Hardware: {_quote(brand)}"))
    for rx, level, code, msg in ((FILL_IN, PROBLEM, "placeholder", "Nicht ausgefüllter Platzhalter"),
                                 (FIXED_TIME, PROBLEM, "time", "Feste Uhrzeit oder festes Datum"),
                                 (FIXED_VALUE, UNSURE, "value", "Fester Wert statt Sensor")):
        hit = [t for t in texts if rx.search(t)]
        if hit:
            out.append(finding(level, code, f"{msg}: {_quote(hit)}"))
    bad = [m for t in texts for m in re.findall(r"\{([^{}]*)\}", t) if m not in TOKENS]
    if bad:
        out.append(finding(PROBLEM, "token", f"Unbekannter Platzhalter: {_quote(bad)}"))
    if not any(l.get("type") in ("sensor", "clock", "bar", "ring", "graph", "cover", "visualizer") for l in layers):
        out.append(finding(UNSURE, "static", "Zeigt weder Werte noch Uhrzeit an."))
    drives = sorted({m.group(1) for l in layers for m in [re.match(r"disk\.([A-Z])\.", str(l.get("sensor", "")))] if m} - {"C"})
    if drives:
        out.append(finding(UNSURE, "drive", f"Laufwerk {', '.join(drives)} gibt es nicht auf jedem PC."))
    risky = [f"{name[7:]} ({fam})" if fam else name[7:] for name, fam in fonts if FONTS.search(f"{name} {fam}")]
    if risky:
        out.append(finding(UNSURE, "font", f"Schrift darf man vermutlich nicht weitergeben: {_quote(risky)}"))
    lang = language_key(language(texts)[0] or "none")
    stated = [language_key(x) for x in str((entry.get("details") or {}).get("language", "")).split(",") if x.strip()]
    if not stated:
        out.append(finding(PROBLEM, "language", "Die Angabe zur Sprache fehlt."))
    elif lang != "none" and lang not in stated:
        out.append(finding(UNSURE, "language", f"Im Theme steht Text auf {LANG_NAMES.get(lang, lang)}, "
                                               "angegeben ist etwas anderes."))
    if isinstance(canvas.get("width"), int) and isinstance(canvas.get("height"), int):
        out += layout(layers, canvas)
    return out


def extract(data):
    """(theme.json, fonts) from a .detheme file: the rules don't need anything more."""
    fonts = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if z.getinfo("theme.json").file_size > MAX_THEME_JSON:
            raise ValueError("theme.json ist zu groß")
        theme = json.loads(z.read("theme.json").decode("utf-8-sig"))
        for i in z.infolist():
            if i.filename.lower().endswith((".ttf", ".otf")) and i.file_size <= 32 << 20:
                fonts.append((i.filename, font_family(z.read(i))))
    return theme, fonts


def check(data, entry):
    """All rules. Problems first."""
    return check_extract(lambda: extract(data), entry)


def check_extract(get, entry):
    try:
        theme, fonts = get()
        out = check_theme(theme, entry, fonts) + check_entry(entry)
    except Exception as e:  # noqa: BLE001 - ein kaputtes Theme darf die Prüfseite nie aufhalten
        return [finding(PROBLEM, "broken", f"Theme ließ sich nicht prüfen ({type(e).__name__}).")]
    return sorted(out, key=lambda f: f["level"] != PROBLEM)


def same_titles(entries):
    """Published themes with the same title in the same size: {Identifier: [other identifiers]}."""
    by = {}
    for e in entries:
        # Different sizes with the same name are an album, not a duplication.
        by.setdefault((fold(e.get("title", "")), e.get("width"), e.get("height")), []).append(e.get("id", ""))
    return {i: [x for x in ids if x != i] for (t, *_), ids in by.items() if t and len(ids) > 1 for i in ids}


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.stdout.reconfigure(encoding="utf-8")
    ids = sys.argv[1:] or sorted(n[:-5] for n in os.listdir(os.path.join(root, "meta")) if n.endswith(".json"))
    n = {PROBLEM: 0, UNSURE: 0, "ok": 0}
    entries = {}
    for tid in ids:
        with open(os.path.join(root, "meta", f"{tid}.json"), encoding="utf-8") as f:
            entries[tid] = json.load(f)
    twins = same_titles(entries.values())
    for tid, entry in entries.items():
        with open(os.path.join(root, "themes", f"{tid}.detheme"), "rb") as f:
            res = [x for x in check(f.read(), entry) if x["code"] != "words"]  # von Hand schon bestätigt
        if tid in twins:
            res.append(finding(UNSURE, "title", f"Gleicher Titel wie {', '.join(twins[tid])}"))
        n[res[0]["level"] if res else "ok"] += 1
        for x in res:
            print(f"{tid}: {'PROBLEM' if x['level'] == PROBLEM else 'Warnung'} [{x['code']}] {x['text']}")
    print(f"{len(ids)} geprüft: {n['ok']} ohne Befund, {n[UNSURE]} mit Warnung, {n[PROBLEM]} mit Problem.")


if __name__ == "__main__":
    main()
