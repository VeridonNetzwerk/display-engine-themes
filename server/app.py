# SPDX-License-Identifier: GPL-3.0-or-later
"""Display Engine – Annahme eigener Themes und Prüf-Dashboard.

Läuft als einzelner Python-Prozess (nur Standardbibliothek, dazu optional `jsonschema`), etwa in
einem Pterodactyl-Container. Ablauf:

1. Display Engine meldet sich per GitHub-Gerätecode an und lädt ein Theme hoch
   (`POST /api/submissions`). Der Server prüft das GitHub-Konto und die Datei und legt sie
   in `DATA_DIR` ab. Öffentlich ist danach noch nichts.
2. Die Verwaltung meldet sich im Dashboard (`/admin`) mit GitHub an, sieht sich Vorschau, jedes
   Bild, Video und jeden Ton sowie alle Texte an und gibt frei, lehnt ab oder sperrt.
3. Freigeben schreibt Theme, Vorschau und Eintrag mit einem Bot-Schlüssel ins Theme-Repository.
   Dort baut ein Workflow `index.json` neu; ab dann erscheint das Theme in „Entdecken“.
4. Likes und Dislikes (`/api/votes`): lesen darf jeder, abstimmen nur mit GitHub-Anmeldung,
   eine Stimme pro Konto und Theme.

Einstellungen über Umgebungsvariablen, siehe `server/README.md`.
"""

import base64
import datetime
import hashlib
import html
import io
import json
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import detheme  # noqa: E402

SCHEMA = os.path.join(ROOT, "tools", "detheme-1.schema.json")
VERSION = "1"


def load_env_file(path):
    """Liest `NAME=Wert`-Zeilen (z. B. `server.env` im Hauptordner). Echte Umgebungsvariablen
    haben Vorrang. Nötig, weil Pterodactyl nur die Variablen des Eggs weitergibt."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except OSError:
        return 0
    n = 0
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        if re.fullmatch(r"[A-Z_][A-Z0-9_]*", k) and k not in os.environ:
            os.environ[k] = v
            n += 1
    return n


ENV_FILE = os.environ.get("DE_ENV_FILE") or os.path.join(ROOT, "server.env")
ENV_LOADED = load_env_file(ENV_FILE)


def env(name, default=""):
    return os.environ.get(name, default).strip()


class Config:
    def __init__(self):
        self.host = env("BIND", "0.0.0.0")
        self.port = int(env("SERVER_PORT") or env("PORT") or "8080")
        self.public_url = env("PUBLIC_URL").rstrip("/")
        self.client_id = env("GITHUB_CLIENT_ID")
        self.client_secret = env("GITHUB_CLIENT_SECRET")
        self.bot_token = env("GITHUB_BOT_TOKEN")
        self.repo = env("THEME_REPO", "VeridonNetzwerk/display-engine-themes")
        self.branch = env("THEME_BRANCH", "main")
        owner = self.repo.split("/")[0]
        self.admins = {a.strip().lower() for a in (env("ADMINS") or owner).split(",") if a.strip()}
        self.data = env("DATA_DIR") or os.path.join(ROOT, "data")
        self.trust_proxy = env("TRUST_PROXY", "0") == "1"
        self.max_upload = int(env("MAX_UPLOAD_MB", "25")) * 1024 * 1024
        self.min_account_days = int(env("MIN_ACCOUNT_DAYS", "7"))
        self.max_pending_user = int(env("MAX_PENDING_PER_USER", "3"))
        self.max_per_day = int(env("MAX_PER_DAY", "10"))
        self.max_pending_total = int(env("MAX_PENDING_TOTAL", "200"))
        self.github_api = env("GITHUB_API", "https://api.github.com")
        self.github_web = env("GITHUB_WEB", "https://github.com")


CFG = Config()
# Eine Lizenz für alle Themes: nutzen, ändern, weitergeben, Urheber nennen.
# Feste Kategorien, gleiche Kennungen wie in der App.
CATEGORIES = {"gaming", "anime", "scifi", "monitor", "minimal", "nature", "vehicles", "abstract", "other"}
LICENSES = ["CC-BY-4.0"]
# Fragebogen beim Teilen, gleiche Schlüssel wie in der App (store.rs, QUESTIONS und COLORS).
DETAIL_KEYS = {"game", "anime", "character", "franchise", "hardware", "style", "motif", "brand", "model",
               "subject", "color", "accent"}
COLORS = {"black", "white", "red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink", "magenta", "brown",
          "gray", "gold", "silver", "beige", "colorful"}
# Fragen je Kategorie (wie QUESTIONS in store.rs); dazu bei allen „color“.
QUESTIONS = {"gaming": ["game", "character"], "anime": ["anime", "character"],
             "scifi": ["franchise", "character"], "monitor": ["hardware"], "minimal": ["style"],
             "nature": ["motif"], "vehicles": ["brand", "model"], "abstract": ["style"], "other": ["subject"]}
DETAIL_LABELS = {"game": "Spiel", "anime": "Anime", "character": "Figur / Objekt", "franchise": "Reihe",
                 "hardware": "Hardware", "style": "Stil", "motif": "Motiv", "brand": "Marke",
                 "model": "Modell", "subject": "Thema", "color": "Hauptfarben",
                 "accent": "Akzentfarben"}
CATEGORY_LABELS = {"gaming": "Gaming", "anime": "Anime", "scifi": "Sci-Fi", "monitor": "Systemmonitor",
                   "minimal": "Minimal", "nature": "Natur", "vehicles": "Fahrzeuge", "abstract": "Abstrakt",
                   "other": "Sonstiges"}
# Farbnamen → fester Schlüssel (sonst bleibt die Farbe freier Text).
COLOR_NAMES = {
    "black": ["schwarz", "dunkel", "black", "dark"], "white": ["weiss", "weiß", "hell", "white", "light"],
    "red": ["rot", "red"], "orange": ["orange"], "yellow": ["gelb", "yellow"], "green": ["grün", "gruen", "green"],
    "cyan": ["türkis", "tuerkis", "cyan", "turquoise"], "blue": ["blau", "blue"],
    "purple": ["lila", "violett", "purple", "violet"], "pink": ["pink", "rosa"],
    "magenta": ["magenta"], "brown": ["braun", "brown"], "gray": ["grau", "gray", "grey"],
    "gold": ["gold", "golden"], "silver": ["silber", "silver"], "beige": ["beige"],
    "colorful": ["bunt", "colorful", "colourful"],
}
COLOR_DE = {"black": "Schwarz", "white": "Weiß", "red": "Rot", "orange": "Orange", "yellow": "Gelb",
            "green": "Grün", "cyan": "Türkis", "blue": "Blau", "purple": "Lila", "pink": "Pink",
            "magenta": "Magenta", "brown": "Braun", "gray": "Grau", "gold": "Gold", "silver": "Silber",
            "beige": "Beige", "colorful": "Bunt"}
THEME_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SUB_ID = re.compile(r"^[a-f0-9]{16}$")
MIME = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "bmp": "image/bmp", "ttf": "font/ttf", "otf": "font/otf",
    "mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime", "wmv": "video/x-ms-wmv",
    "avi": "video/x-msvideo", "mkv": "video/x-matroska", "mp3": "audio/mpeg", "wav": "audio/wav",
    "m4a": "audio/mp4", "aac": "audio/aac", "wma": "audio/x-ms-wma", "flac": "audio/flac",
    "ogg": "audio/ogg",
}

MSG = {
    "auth": ("Bitte melde dich mit GitHub an.", "Please sign in with GitHub."),
    "github_down": ("GitHub ist gerade nicht erreichbar. Bitte versuche es gleich noch einmal.",
                    "GitHub cannot be reached right now. Please try again in a moment."),
    "banned": ("Dein Konto darf keine Themes mehr einreichen.", "Your account may no longer submit themes."),
    "young": ("Dein GitHub-Konto ist jünger als {0} Tage.", "Your GitHub account is younger than {0} days."),
    "pending": ("Du hast schon {0} Themes, die noch geprüft werden. Warte bitte, bis sie angesehen wurden.",
                "You already have {0} themes waiting for review. Please wait until they have been looked at."),
    "daily": ("Heute ist dein Limit von {0} Einreichungen erreicht.", "You reached today's limit of {0} submissions."),
    "full": ("Gerade warten zu viele Themes auf Prüfung. Versuch es später noch einmal.",
             "Too many themes are waiting for review right now. Please try again later."),
    "size": ("Das Theme ist größer als {0} MB.", "The theme is larger than {0} MB."),
    "title": ("Der Name fehlt oder ist zu lang.", "The name is missing or too long."),
    "license": ("Alle Themes stehen unter CC BY 4.0. Bitte Display Engine aktualisieren.",
                "All themes are licensed CC BY 4.0. Please update Display Engine."),
    "original": ("Bei umgewandelten Themes fehlt der ursprüngliche Urheber.",
                 "The original author of this converted theme is missing."),
    "invalid": ("Das Theme hat die Prüfung nicht bestanden.", "The theme did not pass the check."),
    "rate": ("Zu viele Anfragen. Versuch es später noch einmal.", "Too many requests. Please try again later."),
    "off": ("Teilen ist auf diesem Server nicht eingerichtet.", "Sharing is not set up on this server."),
    "vote_banned": ("Dein Konto darf nicht mehr bewerten.", "Your account may no longer rate themes."),
    "vote_young": ("Bewerten geht erst mit einem GitHub-Konto, das mindestens {0} Tage alt ist.",
                   "Rating needs a GitHub account that is at least {0} days old."),
    "unknown_theme": ("Dieses Theme gibt es nicht (mehr).", "This theme does not exist (anymore)."),
    "bad_vote": ("Ungültige Bewertung.", "Invalid rating."),
}


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def clean(s, n, lines=False):
    s = "".join(c for c in (s or "") if (lines and c == "\n") or not unicodedata.category(c).startswith("C"))
    return s.strip()[:n]


def slug(s):
    s = s.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:48].strip("-") or "theme"


# ------------------------------------------------------------------------------------- GitHub

class GitHubError(Exception):
    def __init__(self, status, body):
        super().__init__(f"GitHub {status}: {str(body)[:300]}")
        self.status = status
        self.body = body


def http_json(method, url, token=None, body=None, form=None, timeout=60):
    headers = {"Accept": "application/json", "User-Agent": "display-engine-share/" + VERSION}
    data = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if url.startswith(CFG.github_api):
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            j = json.loads(raw)
        except ValueError:
            j = raw.decode(errors="replace")
        raise GitHubError(e.code, j) from None


class GitHubDown(Exception):
    """GitHub hat nicht geantwortet (Netz, Zeitüberschreitung, 5xx, Ratenlimit).
    Sagt nichts über den Schlüssel: die App darf deshalb nicht abmelden."""


class UserCache:
    """GitHub-Zugangsschlüssel → Konto, 6 Stunden zwischengespeichert (nur der Hash des Schlüssels).

    Nur wenn GitHub den Schlüssel ausdrücklich ablehnt (401), gilt er als ungültig. Kann GitHub
    nicht gefragt werden, hilft ein abgelaufener Eintrag weiter; sonst kommt `GitHubDown`."""

    TTL = 6 * 3600

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}

    def get(self, token):
        if not token or len(token) > 400:
            return None
        key = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            hit = self.items.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
        try:
            _, u = http_json("GET", CFG.github_api + "/user", token=token, timeout=20)
        except GitHubError as e:
            if e.status == 401:
                with self.lock:
                    self.items.pop(key, None)
                return None
            if hit:
                return hit[1]
            raise GitHubDown(str(e)) from None
        except (OSError, ValueError) as e:
            if hit:
                return hit[1]
            raise GitHubDown(str(e)) from None
        user = {"login": u["login"], "id": u["id"], "created_at": u.get("created_at", "")}
        with self.lock:
            if len(self.items) > 5000:
                self.items.clear()
            self.items[key] = (time.time() + self.TTL, user)
        return user


USERS = UserCache()


def account_days(user):
    try:
        created = datetime.datetime.fromisoformat(user["created_at"].replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return 0
    return (datetime.datetime.now(datetime.timezone.utc) - created).days


# -------------------------------------------------------------------------------------- Ablage

class Store:
    """Einreichungen unter DATA_DIR/submissions/<id>/ (theme.detheme, info.json)."""

    def __init__(self, root):
        self.root = root
        self.dir = os.path.join(root, "submissions")
        os.makedirs(self.dir, exist_ok=True)
        self.lock = threading.Lock()
        self.subs = {}
        for sid in os.listdir(self.dir):
            p = os.path.join(self.dir, sid, "info.json")
            if SUB_ID.match(sid) and os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    self.subs[sid] = json.load(f)
        self.bans_path = os.path.join(root, "bans.json")
        self.bans = {}
        if os.path.exists(self.bans_path):
            with open(self.bans_path, encoding="utf-8") as f:
                self.bans = json.load(f)

    def _write(self, path, text):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)

    def save(self, info):
        with self.lock:
            self.subs[info["id"]] = info
            self._write(os.path.join(self.dir, info["id"], "info.json"),
                        json.dumps(info, indent=2, ensure_ascii=False))

    def add(self, info, data):
        d = os.path.join(self.dir, info["id"])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "theme.detheme"), "wb") as f:
            f.write(data)
        self.save(info)

    def theme_path(self, sid):
        return os.path.join(self.dir, sid, "theme.detheme")

    def drop_file(self, sid):
        try:
            os.remove(self.theme_path(sid))
        except OSError:
            pass

    def all(self):
        with self.lock:
            return sorted(self.subs.values(), key=lambda s: s["created"], reverse=True)

    def get(self, sid):
        with self.lock:
            return self.subs.get(sid) if SUB_ID.match(sid or "") else None

    def is_banned(self, user_id):
        return str(user_id) in self.bans

    def ban(self, user, by, reason):
        with self.lock:
            self.bans[str(user["id"])] = {"login": user["login"], "by": by, "reason": reason, "at": now_iso()}
            self._write(self.bans_path, json.dumps(self.bans, indent=2, ensure_ascii=False))


STORE = None


class RateLimit:
    def __init__(self, per_hour):
        self.per_hour = per_hour
        self.lock = threading.Lock()
        self.hits = {}

    def ok(self, key):
        t = time.time()
        with self.lock:
            v = [x for x in self.hits.get(key, []) if x > t - 3600]
            if len(v) >= self.per_hour:
                self.hits[key] = v
                return False
            v.append(t)
            self.hits[key] = v
            if len(self.hits) > 20000:
                self.hits.clear()
            return True


SUBMIT_RATE = RateLimit(30)
API_RATE = RateLimit(600)
VOTE_RATE = RateLimit(300)


MAX_VALUES = 6


def detail_values(v):
    """Mehrere Antworten auf eine Frage stehen kommagetrennt in einem Text („Naruto, One Piece“)."""
    return [x.strip() for x in v.split(",") if x.strip()]


def color_key(x):
    """Bekannte Farbe („Rot“, „red“) → Schlüssel, sonst der Text."""
    f = fold(x)
    for k, names in COLOR_NAMES.items():
        if f == fold(k) or f in (fold(n) for n in names):
            return k
    return x


def clean_details(raw):
    """Antworten aus dem Fragebogen: nur bekannte Schlüssel, je Frage höchstens MAX_VALUES kurze
    Antworten (doppelte fallen weg); bekannte Farben als Schlüssel."""
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    if not isinstance(d, dict):
        return {}
    out = {}
    for k, v in d.items():
        if k not in DETAIL_KEYS or not isinstance(v, str):
            continue
        vals, seen = [], set()
        for x in detail_values(v):
            x = clean(x, 60)
            if k in ("color", "accent") and x:
                x = color_key(x)
            if not x or fold(x) in seen:
                continue
            seen.add(fold(x))
            vals.append(x)
        if vals:
            out[k] = ", ".join(vals[:MAX_VALUES])
    return dict(list(out.items())[:8])


# ------------------------------------------------------------------------------- Bewertungen

TREND_DAYS = 30


class Votes:
    """Likes/Dislikes in DATA_DIR/votes.json: Theme → {GitHub-Konto-ID: [1 oder -1, Unix-Zeit]}.
    Ältere Dateien haben nur die Zahl (ohne Zeit); solche Stimmen zählen nicht zum Trend."""

    def __init__(self, root):
        self.path = os.path.join(root, "votes.json")
        self.lock = threading.Lock()
        self.data = {}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)

    @staticmethod
    def _split(x):
        if isinstance(x, list) and len(x) == 2:
            return x[0], x[1]
        return x, 0

    def counts(self, tid):
        """[Likes, Dislikes, Likes der letzten 30 Tage, Dislikes der letzten 30 Tage]"""
        since = time.time() - TREND_DAYS * 86400
        v = [self._split(x) for x in self.data.get(tid, {}).values()]
        return [sum(x == 1 for x, _ in v), sum(x == -1 for x, _ in v),
                sum(x == 1 and t >= since for x, t in v), sum(x == -1 and t >= since for x, t in v)]

    def all(self):
        with self.lock:
            return {tid: self.counts(tid) for tid in self.data if self.data[tid]}

    def mine(self, user_id):
        uid = str(user_id)
        with self.lock:
            return {tid: self._split(v[uid])[0] for tid, v in self.data.items() if uid in v}

    def set(self, tid, user_id, vote):
        uid = str(user_id)
        with self.lock:
            v = self.data.setdefault(tid, {})
            if vote:
                # Gleiche Stimme noch einmal: Zeitpunkt bleibt (sonst ließe sich der Trend pflegen).
                old, ts = self._split(v.get(uid))
                v[uid] = [vote, ts if old == vote and ts else int(time.time())]
            else:
                v.pop(uid, None)
                if not v:
                    self.data.pop(tid, None)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
            return self.counts(tid)


VOTES = None


class KnownThemes:
    """Kennungen veröffentlichter Themes: meta/ im Checkout, eigene Freigaben und index.json auf
    GitHub (höchstens alle 10 Minuten geholt). Bewertet werden kann nur, was es gibt."""

    def __init__(self):
        self.lock = threading.Lock()
        self.ids = set()
        self.until = 0

    def refresh(self):
        ids = set()
        meta = os.path.join(ROOT, "meta")
        if os.path.isdir(meta):
            ids |= {n[:-5] for n in os.listdir(meta) if n.endswith(".json")}
        ids |= {s["theme_id"] for s in STORE.all() if s.get("theme_id")}
        url = f"https://raw.githubusercontent.com/{CFG.repo}/{CFG.branch}/index.json"
        try:
            _, idx = http_json("GET", url, timeout=20)
            ids |= {t.get("id", "") for t in (idx or {}).get("themes", []) if isinstance(t, dict)}
        except (GitHubError, OSError, ValueError):
            pass
        return {i for i in ids if THEME_ID.match(i or "")}

    def has(self, tid):
        with self.lock:
            fresh = time.time() < self.until
            if fresh and tid in self.ids:
                return True
        if fresh:
            return False
        ids = self.refresh()
        with self.lock:
            self.ids = ids
            self.until = time.time() + 600
            return tid in ids


KNOWN = KnownThemes()


def fold(s):
    """Vergleichsschlüssel für Antworten: ohne Groß/klein, Akzente, Leer- und Satzzeichen."""
    s = s.lower().replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if c.isalnum())


def published_entries():
    """Veröffentlichte Themes (meta/ im Checkout und index.json auf GitHub), je Kennung einmal."""
    entries = {}
    meta = os.path.join(ROOT, "meta")
    if os.path.isdir(meta):
        for n in sorted(os.listdir(meta)):
            if n.endswith(".json"):
                try:
                    with open(os.path.join(meta, n), encoding="utf-8") as f:
                        e = json.load(f)
                    entries[e.get("id") or n[:-5]] = e
                except (OSError, ValueError, AttributeError):
                    pass
    url = f"https://raw.githubusercontent.com/{CFG.repo}/{CFG.branch}/index.json"
    try:
        _, idx = http_json("GET", url, timeout=20)
        for e in (idx or {}).get("themes", []):
            if isinstance(e, dict):
                entries.setdefault(e.get("id", ""), e)
    except (GitHubError, OSError, ValueError):
        pass
    return list(entries.values())


def existing_answers(entries=None):
    """Antworten veröffentlichter Themes je Frage: {Schlüssel: {fold(Antwort): Antwort}}."""
    out = {}
    for e in published_entries() if entries is None else entries:
        for k, v in (e.get("details") or {}).items():
            if isinstance(v, str):
                for x in detail_values(v):
                    out.setdefault(k, {}).setdefault(fold(x), x)
    return out


def answer_stats(entries):
    """Für die Tag-Auswahl der Prüfseite: je Frage (und „tags“) [Antwort, Anzahl Themes, Likes],
    Farben deutsch; bekannte Farben stehen immer zur Wahl."""
    acc = {}
    for e in entries:
        likes = VOTES.counts(e.get("id", ""))[0] if VOTES else 0
        vals = [(k, x) for k, v in (e.get("details") or {}).items() if isinstance(v, str) for x in detail_values(v)]
        vals += [("tags", t) for t in e.get("tags", []) if isinstance(t, str)]
        for k, x in vals:
            if k in ("color", "accent"):
                x = COLOR_DE.get(color_key(x), x)
            row = acc.setdefault(k, {}).setdefault(fold(x), [x, 0, 0])
            row[1] += 1
            row[2] += likes
    for c in COLOR_DE.values():
        for k in ("color", "accent"):
            acc.setdefault(k, {}).setdefault(fold(c), [c, 0, 0])
    return {k: list(v.values()) for k, v in acc.items()}


def canonical_details(details, known):
    """Gleiche Antwort anders geschrieben („genshin impact“, „Genshin-Impact“): die Schreibweise
    des schon veröffentlichten Themes nehmen, damit der Filter in „Entdecken“ nicht zerfällt."""
    out = {}
    for k, v in details.items():
        out[k] = ", ".join(known.get(k, {}).get(fold(x), x) for x in detail_values(v))
    return out


# ----------------------------------------------------------------------------------- Freigabe

def split_anim(data):
    """Nimmt preview.gif aus der .detheme-Datei: Die Animation liegt in previews/, die Theme-Datei
    bleibt so, wie auch ältere Versionen von Display Engine sie lesen. Gibt (Theme, GIF|None)."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if "preview.gif" not in z.namelist():
            return data, None
        anim = z.read("preview.gif")
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as o:
            for i in z.infolist():
                if i.filename != "preview.gif":
                    o.writestr(i, z.read(i), compress_type=i.compress_type)
    return out.getvalue(), anim


def publish(sub, data, by):
    """Schreibt Theme, Vorschau und meta/<id>.json in einem Commit ins Theme-Repository."""
    if not CFG.bot_token:
        raise GitHubError(0, "GITHUB_BOT_TOKEN fehlt")
    api = f"{CFG.github_api}/repos/{CFG.repo}"
    tok = CFG.bot_token
    try:
        _, listing = http_json("GET", f"{api}/contents/meta?ref={CFG.branch}", token=tok)
        taken = {x["name"].rsplit(".", 1)[0] for x in listing or [] if isinstance(x, dict)}
    except GitHubError as e:
        if e.status != 404:
            raise
        taken = set()
    tid = slug(sub["title"])
    if tid in taken:
        tid = f"{tid}-{sub['id'][:6]}"
    if sub.get("details"):
        sub = dict(sub, details=canonical_details(sub["details"], existing_answers()))
    data, anim = split_anim(data)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        preview = z.read("preview.png")
    entry = {
        "id": tid,
        "title": sub["title"],
        "author": sub["author"],
        "description": sub["description"],
        "display": sub.get("display", ""),
        "width": sub.get("width", 0),
        "height": sub.get("height", 0),
        "tags": sub.get("tags", []),
        **({"category": sub["category"]} if sub.get("category") else {}),
        **({"details": sub["details"]} if sub.get("details") else {}),
        "file": f"themes/{tid}.detheme",
        "preview": f"previews/{tid}.png",
        **({"anim": f"previews/{tid}.gif"} if anim else {}),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "license": sub["license"],
        **({"ported_from": sub["ported_from"], "original_author": sub.get("original_author", "")}
           if sub.get("ported_from") else {}),
        "added": datetime.date.today().isoformat(),
        "submitted_by": sub["login"],
        "submission": sub["id"],
    }
    files = [
        (entry["file"], data),
        (entry["preview"], preview),
        *([(entry["anim"], anim)] if anim else []),
        (f"meta/{tid}.json", (json.dumps(entry, indent=2, ensure_ascii=False) + "\n").encode()),
    ]
    commit_files(files, f"Theme {tid} von {sub['login']} (freigegeben von {by})")
    return tid


def commit_files(files, msg):
    """Schreibt Dateien (Pfad, Bytes) als einen Commit auf den Zweig des Theme-Repositorys."""
    api = f"{CFG.github_api}/repos/{CFG.repo}"
    tok = CFG.bot_token
    blobs = []
    for path, content in files:
        _, b = http_json("POST", f"{api}/git/blobs", token=tok, timeout=300,
                         body={"content": base64.b64encode(content).decode(), "encoding": "base64"})
        blobs.append({"path": path, "mode": "100644", "type": "blob", "sha": b["sha"]})
    for _ in range(4):
        _, ref = http_json("GET", f"{api}/git/ref/heads/{CFG.branch}", token=tok)
        head = ref["object"]["sha"]
        _, commit = http_json("GET", f"{api}/git/commits/{head}", token=tok)
        _, tree = http_json("POST", f"{api}/git/trees", token=tok,
                            body={"base_tree": commit["tree"]["sha"], "tree": blobs})
        _, new = http_json("POST", f"{api}/git/commits", token=tok,
                           body={"message": msg, "tree": tree["sha"], "parents": [head]})
        try:
            http_json("PATCH", f"{api}/git/refs/heads/{CFG.branch}", token=tok, body={"sha": new["sha"]})
            return
        except GitHubError as e:
            if e.status != 422:
                raise
            time.sleep(1)
    raise GitHubError(409, "main hat sich mehrfach gleichzeitig geändert")


def publish_bg(sid, by):
    """Freigabe im Hintergrund: Das Dashboard wartet nicht auf GitHub. Bei einem Fehler wartet
    das Theme wieder, mit dem Fehler als Hinweis."""
    sub = STORE.get(sid)
    try:
        with open(STORE.theme_path(sid), "rb") as fh:
            data = fh.read()
        tid = publish(sub, data, by)
    except (GitHubError, OSError, KeyError, ValueError) as e:
        log("Freigabe fehlgeschlagen:", sid, e)
        sub = STORE.get(sid)
        for k in ("decided_by", "decided_at"):
            sub.pop(k, None)
        sub.update(status="pending", notes=[*sub.get("notes", []), f"Freigeben ging nicht: {e}"])
        STORE.save(sub)
        return
    sub = STORE.get(sid)
    sub.update(status="approved", theme_id=tid)
    STORE.save(sub)
    STORE.drop_file(sid)
    log("freigegeben:", sid, "als", tid, "von", by)


def update_meta(sub, by):
    """Geänderte Angaben eines freigegebenen Themes in meta/<id>.json übernehmen. Den Katalog
    (index.json) baut danach der Workflow „index“ neu."""
    if not CFG.bot_token:
        raise GitHubError(0, "GITHUB_BOT_TOKEN fehlt")
    tid = sub["theme_id"]
    api = f"{CFG.github_api}/repos/{CFG.repo}"
    _, cur = http_json("GET", f"{api}/contents/meta/{tid}.json?ref={CFG.branch}", token=CFG.bot_token)
    entry = json.loads(base64.b64decode(cur["content"]).decode("utf-8"))
    details = canonical_details(sub["details"], existing_answers()) if sub.get("details") else {}
    entry.update(title=sub["title"], description=sub.get("description", ""), tags=sub.get("tags", []))
    for k, v in (("category", sub.get("category", "")), ("details", details)):
        if v:
            entry[k] = v
        else:
            entry.pop(k, None)
    commit_files([(f"meta/{tid}.json", (json.dumps(entry, indent=2, ensure_ascii=False) + "\n").encode())],
                 f"Angaben von {tid} geändert (von {by})")


# --------------------------------------------------------------------------------- Dashboard

CSS = """
:root{--bg:#313338;--panel:#2b2d31;--card2:#383a40;--input:#1e1f22;--header:#1e1f22;--line:#3f4147;
--hover:#3a3c42;--btn:#4e5058;--btn-h:#6d6f78;
--text:#f2f3f5;--text2:#dbdee1;--muted:#b5bac1;--dim:#949ba4;--acc:#5865f2;--acc-h:#4752c4;--acc2:#949cf7;
--ok:#23a55a;--bad:#da373c;--warn:#f0b232;--black:#111214}
*{box-sizing:border-box}html{color-scheme:dark}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 "Segoe UI",system-ui,-apple-system,sans-serif}
a{color:var(--acc2);text-decoration:none}a:hover{text-decoration:underline}
code{font:12px Consolas,ui-monospace,monospace;background:var(--input);padding:1px 5px;border-radius:4px;word-break:break-all}
.top{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:2px solid var(--acc);height:56px;
display:flex;align-items:flex-end;gap:22px;padding:0 16px}
.top>*{margin-bottom:8px}.top .nav{margin-bottom:0}
.brand{display:flex;align-items:center;gap:10px;color:var(--text);font-weight:650;font-size:15px}
.brand:hover{text-decoration:none}.brand img{width:34px;height:34px;object-fit:contain}.brand span{color:var(--dim);font-weight:400}
.nav{display:flex;gap:2px}.nav a{color:var(--text2);padding:7px 14px;border-radius:4px 4px 0 0;font-weight:500;
font-size:15px;background:var(--panel)}
.nav a:hover{background:var(--hover);color:var(--text);text-decoration:none}.nav a.on{background:var(--acc);color:#fff}
.user{margin-left:auto;display:flex;align-items:center;gap:10px}
.avatar{width:30px;height:30px;border-radius:50%;background:var(--acc);color:#fff;display:grid;place-items:center;
font-weight:700;font-size:13px;text-transform:uppercase}
main{max-width:1400px;margin:0 auto;padding:16px 16px 60px}
h1{font-size:22px;margin:0;font-weight:650}
h2{font-size:12px;color:var(--dim);letter-spacing:.04em;text-transform:uppercase;margin:26px 0 10px;font-weight:700;
display:flex;align-items:center;gap:8px}
.count{background:var(--card2);color:var(--text2);border-radius:10px;padding:0 8px;font-size:11px;letter-spacing:0}
.muted{color:var(--dim)}.small{font-size:12px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px}
.stat{background:var(--panel);border-radius:6px;padding:12px 16px}
.stat b{display:block;font-size:26px;line-height:1.1;font-weight:650;color:var(--acc2)}.stat span{color:var(--dim);font-size:12px}
.stat.ok b{color:var(--ok)}.stat.bad b{color:var(--bad)}.stat.warn b{color:var(--warn)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px}
.card{background:var(--panel);border-radius:6px;overflow:hidden;color:inherit;display:block;outline:2px solid transparent;
outline-offset:-2px;transition:outline-color .1s}
a.card:hover{text-decoration:none;outline-color:#ffffff70}
.thumb{position:relative;aspect-ratio:4/3;background:var(--black);overflow:hidden}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.thumb .name{position:absolute;left:0;right:0;bottom:0;padding:28px 10px 8px;text-align:center;
background:linear-gradient(180deg,#0000,#000000d0)}
.ctitle{font-weight:600;font-size:14px;color:#fff;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.thumb .by{color:#ffffffb0;font-size:11.5px}
.cbody{padding:8px 10px 10px}
.chips{display:flex;flex-wrap:wrap;gap:4px}
.chip{background:transparent;border:1px solid var(--line);color:var(--text2);border-radius:11px;padding:0 8px;font-size:11.5px}
.pill{display:inline-block;border-radius:11px;padding:1px 9px;font-size:12px;font-weight:600;color:#fff;background:#4e5058;
vertical-align:middle}
.pill.pending{background:var(--acc)}.pill.approved{background:var(--ok)}.pill.rejected{background:var(--bad)}
.empty{background:var(--panel);border-radius:6px;padding:34px;text-align:center;color:var(--dim)}
.empty b{display:block;color:var(--text);font-size:16px;margin-bottom:4px}
.empty i{display:inline-grid;place-items:center;width:44px;height:44px;border-radius:50%;background:#23a55a26;color:var(--ok);
font-style:normal;font-size:22px;margin-bottom:10px}
table.list{width:100%;border-collapse:collapse;background:var(--panel);border-radius:6px;overflow:hidden}
.list th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--dim);font-weight:600;
padding:9px 12px;background:#00000018}
.list td{padding:9px 12px;border-top:1px solid var(--line);vertical-align:top}.list tr:hover td{background:var(--hover)}
.back{display:inline-block;margin-bottom:14px;color:var(--muted)}
.titlebar{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:18px}
.layout{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:12px;align-items:start}
.side{position:sticky;top:70px;display:flex;flex-direction:column;gap:8px}
.box{background:var(--panel);border-radius:6px;padding:14px 16px}
.box h3{margin:0 0 10px;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--dim)}
dl{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;margin:0}dt{color:var(--dim)}dd{margin:0;min-width:0}
.hero{background:var(--black);border-radius:6px;overflow:hidden}
.hero img{width:100%;max-height:470px;object-fit:contain;display:block}
.hint{color:var(--dim);font-size:12px;margin:8px 2px 0}
.desc{white-space:pre-wrap;color:var(--text2);margin:0}
.callout{background:#f0b2321a;color:var(--warn);border-radius:6px;padding:10px 12px}
.assets{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px}
.assets figure{margin:0;background:var(--panel);border-radius:6px;overflow:hidden}
.assets img,.assets video{width:100%;height:180px;object-fit:contain;background:var(--black);display:block}
.assets audio{width:100%;margin:12px 0 0;display:block}
.font{height:180px;display:grid;place-items:center;background:var(--black);font-size:54px;color:var(--text2)}
figcaption{font-size:12px;color:var(--muted);padding:8px 10px;word-break:break-all}
.texts{list-style:none;margin:0;padding:0}.texts li{padding:6px 0;border-top:1px solid var(--line)}
.texts li:first-child{border-top:0}.texts code{margin-right:8px}
details summary{cursor:pointer;color:var(--muted);margin:22px 0 8px}
pre{background:var(--input);padding:12px;border-radius:6px;overflow:auto;max-height:440px;
font:12px/1.45 Consolas,ui-monospace,monospace}
form{margin:0}.stack{display:flex;flex-direction:column;gap:8px}
.check{display:flex;gap:8px;align-items:flex-start;color:var(--text2);font-size:13px;cursor:pointer}
.check input{margin-top:3px;accent-color:var(--ok)}
hr{border:0;border-top:1px solid var(--line);margin:14px 0}
button{border:0;border-radius:4px;padding:9px 16px;color:#fff;background:var(--btn);font:inherit;font-weight:500;cursor:pointer;
transition:background .09s}button:hover{background:var(--btn-h)}
button.ok{background:var(--acc)}button.ok:hover{background:var(--acc-h)}
button.bad{background:var(--bad)}button.bad:hover{background:#a12d2f}button.acc{background:var(--acc)}
button.ghost{background:var(--btn);color:var(--text);padding:6px 12px}
button.ghost:hover{background:var(--btn-h)}button.wide{width:100%}
select,input[type=text],textarea{width:100%;background:var(--input);color:var(--text);border:1px solid transparent;
border-radius:4px;padding:8px 10px;font:inherit;resize:vertical}
select:focus,input[type=text]:focus,textarea:focus{outline:0;border-color:var(--acc)}
details.ban summary{margin:0;color:var(--bad);font-size:13px}
.hello{min-height:calc(100vh - 56px);display:grid;place-items:center;padding:24px}
.hello .box{max-width:460px;text-align:center;padding:34px 30px}
.hello img{width:96px;height:96px;object-fit:contain}.hello h1{margin:12px 0 6px}.hello p{color:var(--text2)}
.btn{display:inline-block;background:var(--acc);color:#fff;border-radius:4px;padding:10px 18px;font-weight:600;margin-top:8px}
.btn:hover{background:var(--acc-h);text-decoration:none}
.toolbar{display:flex;gap:8px;align-items:center;margin-bottom:8px;flex-wrap:wrap}
.toolbar input{flex:1;min-width:220px}.toolbar select{width:auto;min-width:160px}
.list th[data-sort]{cursor:pointer;user-select:none}.list th[data-sort]:hover{color:var(--text)}
.list th.asc:after{content:" ▲"}.list th.desc:after{content:" ▼"}
.list td.t a{color:var(--text);font-weight:600}.list td .id{display:block;color:var(--dim);font-size:11.5px}
.tagbox{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.tag{display:inline-flex;align-items:center;gap:2px;background:var(--acc);color:#fff;border-radius:14px;
padding:3px 4px 3px 11px;font-size:13px;font-weight:500}
.tag button{background:transparent;color:#fff;padding:0 6px;border-radius:10px;font-size:15px;line-height:18px;opacity:.85}
.tag button:hover{background:#ffffff26;opacity:1}
button.addpill{background:var(--card2);color:var(--text2);border-radius:14px;padding:4px 12px;font-size:13px}
button.addpill:hover{background:var(--btn-h);color:#fff}
.tsearch{position:relative}.tsearch input[type=text]{border-radius:17px;padding:7px 34px 7px 14px}
.tsearch .x{position:absolute;right:3px;top:3px;background:transparent;color:var(--muted);padding:3px 9px;border-radius:14px}
.tsearch .x:hover{background:var(--hover);color:var(--text)}
.tlist{list-style:none;margin:4px 0 0;padding:4px 0;background:var(--input);border-radius:6px;max-height:252px;overflow:auto;
box-shadow:0 8px 20px #0006}
.tlist li{padding:6px 12px;cursor:pointer}.tlist li b{display:block;font-weight:600;font-size:13px;color:var(--text)}
.tlist li span{font-size:11.5px;color:var(--dim)}.tlist li.on,.tlist li:hover{background:#5865f229}
.tlist li.new b{color:var(--acc2)}
.tagf{display:flex;flex-direction:column;gap:6px}.tagf[hidden]{display:none}
.ferr{color:var(--bad);font-size:12.5px;margin:0;background:#da373c1a;border-radius:4px;padding:8px 10px}
.ic{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;
vertical-align:-3px;margin-right:7px}
.nav a{border:1px solid var(--line);border-bottom:0}.nav a.on{border-color:var(--acc)}
h2{font-size:14px;color:var(--text);text-transform:none;letter-spacing:0;font-weight:600;padding-bottom:6px;
border-bottom:2px solid var(--acc)}
.box h3{font-size:13px;color:var(--text);text-transform:none;letter-spacing:0;font-weight:600;padding-bottom:6px;
border-bottom:2px solid var(--acc)}
.pill{text-transform:uppercase;font-size:10.5px;font-weight:700;letter-spacing:.03em;border-radius:3px;padding:2px 7px}
.pill.publishing{background:var(--warn);color:#111}
.sbox{position:relative;flex:1;min-width:220px;display:block}.sbox input{padding-right:34px}
.sbox .ic{position:absolute;right:4px;top:10px;color:var(--dim)}
.list td.tm{width:76px;padding:6px 0 6px 10px;vertical-align:middle}.list td.t{vertical-align:middle;padding-left:14px}
.tmb{display:block;width:64px;height:40px;padding:0;border-radius:4px;overflow:hidden;background:var(--black);
outline:2px solid transparent;outline-offset:-2px}
.tmb:hover{background:var(--black);outline-color:var(--acc)}.tmb img{width:100%;height:100%;object-fit:cover;display:block}
.tmb.none{display:grid;place-items:center;color:var(--dim)}
.flash{display:flex;align-items:center;gap:10px;background:#f0b2321a;color:var(--warn);border-radius:6px;
padding:10px 14px;margin-bottom:12px}.flash.ok{background:#23a55a1f;color:var(--ok)}.flash.bad{background:#da373c1f;color:var(--bad)}
.spin{width:16px;height:16px;border-radius:50%;border:2px solid currentColor;border-right-color:transparent;
animation:spin .8s linear infinite;flex:none}@keyframes spin{to{transform:rotate(360deg)}}
.lb{position:fixed;inset:0;z-index:20;background:#000000c8;display:grid;place-items:center;padding:30px}
.lb .in{background:var(--panel);border-radius:8px;max-width:min(1200px,96vw);overflow:hidden;border:1px solid var(--line)}
.lb .hd{display:flex;align-items:center;gap:10px;padding:10px 14px;font-weight:600}
.lb .hd button{margin-left:auto}
.lb .pic{background:var(--black);min-width:min(640px,90vw);min-height:200px;display:grid;place-items:center}
.lb .pic img{max-width:100%;max-height:78vh;display:block}
.lb .load{display:flex;gap:10px;align-items:center;color:var(--muted)}
@media (max-width:900px){.layout{grid-template-columns:1fr}.side{position:static}.nav{display:none}}
"""


ADMIN_JS = r"""
document.addEventListener("DOMContentLoaded", () => {
  editForm();
  const t = document.getElementById("done");
  if (!t) return;
  const q = document.getElementById("q"), st = document.getElementById("st"), n = document.getElementById("n");
  const body = t.tBodies[0], rows = [...body.rows];
  const apply = () => {
    const w = q ? q.value.trim().toLowerCase() : "", s = st ? st.value : "";
    let c = 0;
    for (const r of rows) {
      const ok = (!s || r.dataset.status === s) && (!w || w.split(/\s+/).every(x => r.dataset.text.includes(x)));
      r.hidden = !ok;
      if (ok) c++;
    }
    if (n) n.textContent = c;
  };
  if (q) q.addEventListener("input", apply);
  if (st) st.addEventListener("change", apply);
  const heads = [...t.tHead.rows[0].cells];
  heads.forEach((th, i) => {
    if (!th.dataset.sort) return;
    th.addEventListener("click", () => {
      const dir = th.classList.contains("asc") ? -1 : 1;
      heads.forEach(h => h.classList.remove("asc", "desc"));
      th.classList.add(dir > 0 ? "asc" : "desc");
      const v = r => r.cells[i].dataset.v ?? r.cells[i].textContent.trim();
      rows.sort((a, b) => v(a).localeCompare(v(b), "de", { numeric: true, sensitivity: "base" }) * dir);
      for (const r of rows) body.appendChild(r);
    });
  });
  apply();
});
"""


ADMIN_JS += r"""
function fold(s) {
  s = s.toLowerCase().replace(/ß/g, "ss").replace(/ä/g, "ae").replace(/ö/g, "oe").replace(/ü/g, "ue");
  return s.normalize("NFKD").replace(/[^\p{L}\p{N}]/gu, "");
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function editForm() {
  const form = document.querySelector("form.edit");
  if (!form) return;
  const data = JSON.parse(document.getElementById("answers").textContent || "{}");
  const cat = form.querySelector("select[data-cat]");
  const order = JSON.parse(cat.dataset.q || "{}");
  const sync = () => {
    for (const f of form.querySelectorAll(".tagf[data-cats]")) {
      const cats = f.dataset.cats.split(" ");
      f.hidden = !(cats.includes("*") || cats.includes(cat.value));
    }
    // Fragen in der Reihenfolge der Kategorie (wie in der App), Farben danach
    const color = form.querySelector('.tagf[data-key="color"]');
    for (const k of order[cat.value] || [])
      color.before(form.querySelector(`.tagf[data-key="${k}"]`));
  };
  cat.addEventListener("change", sync);
  sync();
  const pickers = [...form.querySelectorAll(".tagf")].map(f => tagPicker(f, data[f.dataset.key] || []));
  const err = form.querySelector(".ferr");
  form.addEventListener("submit", ev => {
    const open = pickers.find(p => !p.field.hidden && p.pending());
    if (open) {
      ev.preventDefault();
      err.textContent = `„${open.pending()}“ bei ${open.label} ist noch nicht ausgewählt. Wähle es aus der Liste ` +
        "(Enter nimmt den ersten Eintrag) oder leere das Suchfeld.";
      err.hidden = false;
      open.focus();
    }
  });
}

function tagPicker(field, known) {
  const input = field.querySelector("input.tagval");
  const label = field.querySelector("label").textContent;
  const max = +field.dataset.max || 6;
  let vals = input.value.split(",").map(x => x.trim()).filter(Boolean);
  input.type = "hidden";
  const box = el("div", "tagbox");
  const search = el("div", "tsearch");
  const q = el("input");
  q.type = "text";
  q.placeholder = "Suchen oder neu anlegen …";
  q.autocomplete = "off";
  const x = el("button", "x", "×");
  x.type = "button";
  x.title = "Schließen";
  const list = el("ul", "tlist");
  search.append(q, x, list);
  search.hidden = true;
  field.append(box, search);
  let items = [], active = 0;

  const save = () => { input.value = vals.join(", "); };
  const render = () => {
    box.replaceChildren();
    vals.forEach((v, i) => {
      const t = el("span", "tag", v);
      const rm = el("button", "", "×");
      rm.type = "button";
      rm.title = "Entfernen";
      rm.onclick = () => { vals.splice(i, 1); save(); render(); };
      t.append(rm);
      box.append(t);
    });
    if (vals.length < max && search.hidden) {
      const add = el("button", "addpill", "+ Hinzufügen");
      add.type = "button";
      add.onclick = open;
      box.append(add);
    }
  };
  const options = () => {
    const t = q.value.trim().replace(/,/g, " ");
    const tf = fold(t);
    const chosen = new Set(vals.map(fold));
    const rest = known.filter(k => !chosen.has(fold(k[0])));
    if (!tf) return [...rest].sort((a, b) => b[1] - a[1] || b[2] - a[2]).slice(0, 12);
    const hits = rest.filter(k => fold(k[0]).includes(tf))
      .sort((a, b) => fold(b[0]).startsWith(tf) - fold(a[0]).startsWith(tf) || b[1] - a[1] || b[2] - a[2])
      .slice(0, 20);
    const exists = known.some(k => fold(k[0]) === tf) || chosen.has(tf);
    // Treffer zuerst (Enter nimmt den vorhandenen Eintrag), „Neu anlegen“ danach.
    return exists ? hits : [...hits, [t, 0, 0, true]];
  };
  const draw = () => {
    items = options();
    active = Math.min(active, Math.max(items.length - 1, 0));
    list.replaceChildren();
    items.forEach((it, i) => {
      const li = el("li", (it[3] ? "new " : "") + (i === active && q.value.trim() ? "on" : ""));
      li.append(el("b", "", it[3] ? `Neu anlegen: „${it[0]}“` : it[0]),
        el("span", "", it[3] ? "Gibt es noch bei keinem Theme"
          : `${it[1] === 1 ? "1 Theme" : it[1] + " Themes"} · ${it[2] === 1 ? "1 Like" : it[2] + " Likes"}`));
      li.onmousedown = ev => { ev.preventDefault(); pick(it[0]); };
      list.append(li);
    });
    list.hidden = !items.length;
  };
  function open() {
    search.hidden = false;
    render();
    q.value = "";
    active = 0;
    draw();
    q.focus();
  }
  const close = () => { q.value = ""; search.hidden = true; render(); };
  const pick = t => {
    t = t.replace(/,/g, " ").trim();
    if (t && vals.length < max && !vals.some(v => fold(v) === fold(t))) vals.push(t);
    save();
    close();
  };
  q.addEventListener("input", () => { active = 0; draw(); });
  q.addEventListener("keydown", ev => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      if (items.length && q.value.trim()) pick(items[active][0]);
    } else if (ev.key === "Escape") {
      ev.preventDefault();
      close();
    } else if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      active = (active + (ev.key === "ArrowDown" ? 1 : items.length - 1)) % Math.max(items.length, 1);
      draw();
    } else if (ev.key === "Backspace" && !q.value && vals.length) {
      vals.pop();
      save();
      render();
      draw();
    }
  });
  x.onclick = close;
  render();
  return {
    field, label,
    pending: () => search.hidden ? "" : q.value.trim(),
    focus: () => q.focus(),
  };
}

// Vorschau großer Ansicht: erst die Animation aus dem Repository, sonst das Standbild.
document.addEventListener("click", ev => {
  const b = ev.target.closest(".tmb[data-png]");
  if (!b) return;
  const lb = el("div", "lb"), box = el("div", "in"), hd = el("div", "hd", b.dataset.title);
  const close = el("button", "ghost", "Schließen"), pic = el("div", "pic");
  const load = el("div", "load"); load.append(el("span", "spin"), el("span", "", "Lade Vorschau …"));
  pic.append(load); hd.append(close); box.append(hd, pic); lb.append(box); document.body.append(lb);
  const img = new Image();
  let fallback = b.dataset.gif !== b.dataset.png;
  img.onload = () => { pic.replaceChildren(img); };
  img.onerror = () => {
    if (fallback) { fallback = false; img.src = b.dataset.png; return; }
    load.lastChild.textContent = "Vorschau nicht gefunden.";
    load.firstChild.remove();
  };
  img.src = b.dataset.gif;
  const end = () => { lb.remove(); document.removeEventListener("keydown", esc); };
  const esc = e => { if (e.key === "Escape") end(); };
  close.addEventListener("click", end);
  lb.addEventListener("click", e => { if (e.target === lb) end(); });
  document.addEventListener("keydown", esc);
});

// Hintergrund-Freigabe: Stand nachfragen, bis sie fertig ist, ohne die Seite neu zu laden.
document.addEventListener("DOMContentLoaded", () => {
  for (const node of document.querySelectorAll("[data-poll]")) {
    const id = node.dataset.poll;
    const tick = async () => {
      let r;
      try { r = await (await fetch(`/admin/s/${id}/status`, { credentials: "same-origin" })).json(); }
      catch { return setTimeout(tick, 4000); }
      if (r.status === "publishing") return setTimeout(tick, 2000);
      const pill = node.querySelector(".pill");
      if (pill) { pill.className = "pill " + r.status; pill.textContent = r.text; }
      if (node.classList.contains("flash")) {
        const ok = r.status === "approved";
        node.classList.add(ok ? "ok" : "bad");
        node.querySelector(".spin")?.remove();
        node.querySelector(".ft").textContent = ok
          ? `Veröffentlicht als „${r.theme_id}“. Der Katalog aktualisiert sich in ein, zwei Minuten.`
          : "Veröffentlichen ging nicht. Das Theme wartet wieder; der Fehler steht bei ihm unter Angaben.";
      }
    };
    setTimeout(tick, 1500);
  }
});
"""


def raw_url(path):
    """Datei im Theme-Repository (öffentlich, über raw.githubusercontent.com)."""
    return f"https://raw.githubusercontent.com/{CFG.repo}/{CFG.branch}/{urllib.parse.quote(path)}"


def thumb_cell(x):
    """Kleines Vorschaubild für die Tabelle. Freigegebene Themes kommen aus dem Repository (Klick
    lädt die Animation), wartende vom Server; abgelehnte haben keine Datei mehr."""
    tid = x.get("theme_id")
    if x["status"] == "approved" and tid:
        png, gif = raw_url(f"previews/{tid}.png"), raw_url(f"previews/{tid}.gif")
    elif x["status"] == "publishing":
        png = gif = f'/admin/s/{x["id"]}/file?name=preview.png'
    else:
        return '<span class="tmb none" title="Datei nach der Entscheidung gelöscht">–</span>'
    return (f'<button type="button" class="tmb" data-png="{esc(png)}" data-gif="{esc(gif)}" '
            f'data-title="{esc(x["title"])}" title="Vorschau ansehen"><img loading="lazy" src="{esc(png)}" alt=""></button>')


def done_table(done, tools):
    """Entschiedene Einreichungen als Tabelle; mit `tools` durchsuchbar, filterbar und sortierbar."""
    bar = ""
    if tools:
        bar = ('<div class="toolbar"><span class="sbox"><input type="text" id="q" placeholder="Suchen: Titel, Konto, '
               f'Kategorie, Grund …" autofocus>{icon("search")}</span>'
               '<select id="st"><option value="">Alle Entscheidungen</option><option value="approved">freigegeben</option>'
               '<option value="rejected">abgelehnt</option></select>'
               f'<span class="muted small"><b id="n">{len(done)}</b> Einträge</span></div>')
    rows = ""
    for x in done:
        words = [x["title"], x["login"], x.get("theme_id", ""), CATEGORY_LABELS.get(x.get("category", ""), ""),
                 x.get("reason", ""), x.get("decided_by", ""), status_text(x["status"]), " ".join(x.get("tags", [])),
                 *(show_values(k, v) for k, v in x.get("details", {}).items())]
        when = x.get("decided_at") or x["created"]
        rows += (f'<tr data-status="{esc(x["status"])}" data-text="{esc(" ".join(words).lower())}"'
                 + (f' data-poll="{x["id"]}"' if x["status"] == "publishing" else "") + '>'
                 f'<td class="tm">{thumb_cell(x)}</td>'
                 f'<td class="t"><a href="/admin/s/{x["id"]}">{esc(x["title"])}</a>'
                 + (f'<span class="id">{esc(x["theme_id"])}</span>' if x.get("theme_id") else "") + '</td>'
                 f'<td>{esc(x["login"])}</td>'
                 f'<td class="muted">{esc(CATEGORY_LABELS.get(x.get("category", ""), "–"))}</td>'
                 f'<td data-v="{esc(x["status"])}"><span class="pill {x["status"]}">{status_text(x["status"])}</span></td>'
                 f'<td class="muted" data-v="{esc(when)}">{esc(when[:10])} <span class="small">({ago(when)})</span></td>'
                 f'<td class="muted">{esc(x.get("decided_by", ""))}</td>'
                 f'<td class="muted">{esc(x.get("reason", ""))}</td></tr>')
    return (bar + '<table class="list" id="done"><thead><tr><th></th><th data-sort="1">Theme</th><th data-sort="1">Von</th>'
            '<th data-sort="1">Kategorie</th><th data-sort="1">Status</th><th data-sort="1">Entschieden</th>'
            '<th data-sort="1">Durch</th><th>Grund</th></tr></thead><tbody>' + rows + '</tbody></table>')


def esc(s):
    return html.escape(str(s), quote=True)


def ago(iso):
    """„vor 5 Min.“ aus einem ISO-Zeitstempel."""
    try:
        t = datetime.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    sec = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds())
    if sec < 60:
        return "gerade eben"
    for n, unit in ((86400, "Tag"), (3600, "Std."), (60, "Min.")):
        if sec >= n:
            v = sec // n
            return f"vor {v} {unit}" + ("en" if unit == "Tag" and v != 1 else "")
    return ""


def size_text(n):
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, n // 1024)} KB"


ICONS = {"grid": "M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z", "check": "M5 12l5 5 9-10",
         "search": "M10.5 4a6.5 6.5 0 1 0 .01 0M15.5 15.5L20 20"}


def icon(name):
    """Strich-Symbol wie in der App (24×24)."""
    return (f'<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="{ICONS[name]}"/></svg>')


def page(title, body, session=None, nav=""):
    """Seitenrahmen. Ohne Sitzung (Startseite, Fehler) steht der Inhalt in einer Karte in der Mitte."""
    right = ""
    links = ""
    if session:
        right = (f'<div class="user"><div class="avatar">{esc(session["login"][:1])}</div>'
                 f'<span class="muted">{esc(session["login"])}</span>'
                 f'<form method="post" action="/admin/logout"><input type="hidden" name="csrf" value="{esc(session["csrf"])}">'
                 '<button class="ghost">Abmelden</button></form></div>')
        links = '<nav class="nav">' + "".join(
            f'<a href="{h}"{" class=on" if nav == k else ""}>{icon(i)}{t}</a>'
            for k, h, t, i in (("list", "/admin", "Übersicht", "grid"),
                               ("done", "/admin?ansicht=entschieden", "Entschieden", "check"))) + "</nav>"
        content = f"<main>{body}</main>"
    else:
        content = f'<div class="hello"><div class="box"><img src="/static/icon.png" alt="">{body}</div></div>'
    return (f'<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{esc(title)} · Display Engine</title>'
            f'<link rel="icon" href="/static/icon.png"><style>{CSS}</style><script src="/static/admin.js" defer></script></head><body>'
            f'<header class="top"><a class="brand" href="/admin"><img src="/static/icon.png" alt="">Display Engine '
            f'<span>Theme-Prüfung</span></a>{links}{right}</header>{content}</body></html>')


def theme_texts(theme):
    """Alle Texte, die ein Theme anzeigt oder beschreibt (zum Prüfen auf Anstößiges)."""
    out = []
    meta = theme.get("meta") or {}
    for k in ("name", "author", "license", "origin"):
        if isinstance(meta.get(k), str) and meta[k]:
            out.append((f"meta.{k}", meta[k]))
    for t in meta.get("tags") or []:
        if isinstance(t, str):
            out.append(("meta.tags", t))

    def walk(v, where):
        if isinstance(v, dict):
            for k, x in v.items():
                if isinstance(x, str) and k in ("text", "label", "prefix", "suffix", "name", "value", "unit") and x:
                    out.append((f"{where}.{k}", x))
                elif isinstance(x, (dict, list)):
                    walk(x, f"{where}.{k}")
        elif isinstance(v, list):
            for i, x in enumerate(v):
                walk(x, f"{where}[{i}]")

    walk(theme.get("layers", []), "layers")
    walk(theme.get("properties", []), "properties")
    return out


def show_values(k, v):
    """Antworten zum Anzeigen: bekannte Farben deutsch."""
    vals = detail_values(v)
    return ", ".join(COLOR_DE.get(x, x) for x in vals) if k in ("color", "accent") else ", ".join(vals)


def edit_box(sub, sid, c):
    """Formular „Angaben bearbeiten“ auf der Prüfseite. Alle Fragen stehen im Formular; die
    gewählte Kategorie blendet die passenden ein (admin.js). Antworten und Stichwörter wählt man
    wie in der App aus einer Liste (mit Anzahl Themes und Likes) oder legt sie neu an."""
    entries = published_entries()
    cat = sub.get("category", "")
    opts = "".join(f'<option value="{k}"{" selected" if k == cat else ""}>{esc(l)}</option>'
                   for k, l in CATEGORY_LABELS.items())
    opts = f'<option value=""{" selected" if not cat else ""}>automatisch</option>' + opts
    details = sub.get("details", {})
    keys = []
    for q in QUESTIONS.values():
        keys += [k for k in q if k not in keys]
    fields = ""
    for k in keys + ["color", "accent"]:
        cats = " ".join(c for c, q in QUESTIONS.items() if k in q) if k not in ("color", "accent") else "*"
        shown = k in ("color", "accent") or cat in cats.split()
        fields += (f'<div class="tagf" data-key="{k}" data-max="{MAX_VALUES}" data-cats="{cats}"{"" if shown else " hidden"}>'
                   f'<label class="small muted">{esc(DETAIL_LABELS.get(k, k))}</label>'
                   f'<input type="text" class="tagval" name="d_{k}" maxlength="400" '
                   f'value="{esc(show_values(k, details.get(k, "")))}"></div>')
    data = json.dumps(answer_stats(entries), ensure_ascii=False).replace("</", "<\\/")
    return ('<div class="box"><h3>Angaben bearbeiten</h3>'
            f'<form class="stack edit" method="post" action="/admin/s/{sid}/edit">{c}'
            f'<script type="application/json" id="answers">{data}</script>'
            '<label class="small muted">Titel</label>'
            f'<input type="text" name="title" maxlength="80" required value="{esc(sub["title"])}">'
            '<label class="small muted">Kategorie</label>'
            f'<select name="category" data-cat="1" data-q="{esc(json.dumps(QUESTIONS))}">{opts}</select>'
            + fields +
            '<div class="tagf" data-key="tags" data-max="12"><label class="small muted">Stichwörter</label>'
            f'<input type="text" class="tagval" name="tags" maxlength="400" value="{esc(", ".join(sub.get("tags", [])))}"></div>'
            '<label class="small muted">Beschreibung</label>'
            f'<textarea name="description" rows="3" maxlength="1000">{esc(sub.get("description", ""))}</textarea>'
            '<p class="ferr" hidden></p>'
            + ('<p class="muted small" style="margin:0">Das Theme ist schon veröffentlicht: Speichern ändert '
               'seinen Eintrag im Katalog (meta/), der Katalog wird danach automatisch neu gebaut.</p>'
               '<button class="ok wide">Speichern und im Katalog ändern</button>' if sub["status"] == "approved"
               else '<button class="wide">Speichern</button>') + '</form></div>')


def sub_card(s):
    chips = [esc(s["license"]), size_text(s.get("size", 0))]
    if s.get("ported_from"):
        chips.insert(0, "Portiert")
    if s.get("width"):
        chips.append(f'{s["width"]}×{s["height"]}')
    chips += [esc(t) for t in s.get("tags", [])[:3]]
    return (f'<a class="card" href="/admin/s/{s["id"]}"><div class="thumb">'
            f'<img loading="lazy" src="/admin/s/{s["id"]}/file?name=preview.png" alt="">'
            f'<div class="name"><div class="ctitle">{esc(s["title"])}</div>'
            f'<div class="by">{esc(s["login"])} · {ago(s["created"])}</div></div></div>'
            '<div class="cbody"><div class="chips">' + "".join(f'<span class="chip">{c}</span>' for c in chips)
            + '</div></div></a>')


def status_text(st):
    return {"pending": "wartet", "approved": "freigegeben", "rejected": "abgelehnt",
            "publishing": "wird veröffentlicht …"}.get(st, st)


# ------------------------------------------------------------------------------------ Server

SESSIONS = {}
OAUTH_STATES = {}
SESS_LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server_version = "DisplayEngineShare/" + VERSION
    sys_version = ""
    timeout = 120

    # ---------- Hilfen
    def log_message(self, fmt, *args):
        pass

    def client_ip(self):
        if CFG.trust_proxy:
            fwd = self.headers.get("X-Forwarded-For", "")
            if fwd:
                return fwd.split(",")[0].strip()
        return self.client_address[0]

    def lang(self):
        return 1 if self.headers.get("Accept-Language", "").lower().startswith("en") else 0

    def send(self, status, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status, obj):
        self.send(status, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def error(self, status, code, *fmt, **extra):
        de, en = MSG[code]
        self.json(status, {"error": code, "message": de.format(*fmt), "message_en": en.format(*fmt), **extra})

    def html(self, status, text, headers=None):
        h = {"Content-Security-Policy": "default-src 'none'; img-src 'self' https://raw.githubusercontent.com; media-src 'self'; connect-src 'self'; "
                                        "style-src 'unsafe-inline'; script-src 'self'; form-action 'self' https://github.com; "
                                        "frame-ancestors 'none'; base-uri 'none'"}
        h.update(headers or {})
        self.send(status, text, "text/html; charset=utf-8", h)

    def redirect(self, to, headers=None):
        h = {"Location": to}
        h.update(headers or {})
        self.send(303, b"", headers=h)

    def bearer(self):
        a = self.headers.get("Authorization", "")
        return a[7:].strip() if a.lower().startswith("bearer ") else ""

    def read_body(self, limit):
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return None
        if n < 0 or n > limit:
            return None
        data = bytearray()
        while len(data) < n:
            chunk = self.rfile.read(min(1 << 20, n - len(data)))
            if not chunk:
                return None
            data += chunk
        return bytes(data)

    def form(self):
        raw = self.read_body(64 * 1024)
        if raw is None:
            return {}
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode("utf-8", "replace")).items()}

    def session(self):
        c = self.headers.get("Cookie", "")
        m = re.search(r"(?:^|;\s*)de_admin=([A-Za-z0-9_-]{20,})", c)
        if not m:
            return None
        with SESS_LOCK:
            s = SESSIONS.get(m.group(1))
            if s and s["expires"] > time.time():
                return s
        return None

    # ---------- Verteiler
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not API_RATE.ok(self.client_ip()):
            return self.error(429, "rate")
        u = urllib.parse.urlsplit(self.path)
        p, q = u.path, urllib.parse.parse_qs(u.query)
        if p == "/":
            return self.html(200, page("Theme-Prüfung", '<h1>Display Engine</h1><p>Hier kommen eigene Themes für '
                                       '„Entdecken“ an und werden von Hand geprüft, bevor sie öffentlich werden.</p>'
                                       '<a class="btn" href="/admin">Zum Dashboard</a><p class="muted small">'
                                       '<a href="https://github.com/VeridonNetzwerk/display-engine">Display Engine auf GitHub</a>'
                                       '</p>'))
        if p in ("/static/icon.png", "/favicon.ico"):
            return self.static_icon()
        if p == "/static/admin.js":
            return self.send(200, ADMIN_JS.encode(), "text/javascript; charset=utf-8",
                             {"Cache-Control": "no-cache"})
        if p == "/api/health":
            return self.json(200, {"ok": True, "version": VERSION})
        if p == "/api/config":
            return self.json(200, {"client_id": CFG.client_id, "max_upload": CFG.max_upload,
                                   "licenses": LICENSES, "repo": CFG.repo,
                                   "enabled": bool(CFG.client_id and CFG.bot_token)})
        if p == "/api/submissions":
            return self.api_mine()
        if p == "/api/votes":
            return self.api_votes()
        if p == "/admin/login":
            return self.admin_login()
        if p == "/admin/callback":
            return self.admin_callback(q)
        if p.startswith("/admin"):
            s = self.session()
            if not s:
                return self.redirect("/admin/login")
            if p in ("/admin", "/admin/"):
                return self.admin_list(s, q)
            m = re.match(r"^/admin/s/([a-f0-9]{16})(/file|/status)?$", p)
            if m and m.group(2) == "/status":
                x = STORE.get(m.group(1)) or {}
                return self.json(200, {"status": x.get("status", ""), "text": status_text(x.get("status", "")),
                                       "theme_id": x.get("theme_id", "")})
            if m and m.group(2):
                return self.admin_file(m.group(1), (q.get("name") or [""])[0])
            if m:
                return self.admin_detail(s, m.group(1))
        self.send(404, "Nicht gefunden")

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        p = u.path
        if p == "/api/submissions":
            return self.api_submit()
        if p == "/api/votes":
            return self.api_vote()
        if p.startswith("/admin/"):
            s = self.session()
            f = self.form()
            if not s or not secrets.compare_digest(f.get("csrf", ""), s["csrf"]):
                return self.send(403, "Sitzung abgelaufen – bitte neu anmelden.")
            if p == "/admin/logout":
                with SESS_LOCK:
                    SESSIONS.pop(s["sid"], None)
                return self.redirect("/", {"Set-Cookie": "de_admin=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax"})
            m = re.match(r"^/admin/s/([a-f0-9]{16})/edit$", p)
            if m:
                return self.admin_edit(s, m.group(1), f)
            m = re.match(r"^/admin/s/([a-f0-9]{16})/(approve|reject|ban)$", p)
            if m:
                return self.admin_action(s, m.group(1), m.group(2), f)
        self.send(404, "Nicht gefunden")

    # ---------- API für Display Engine
    def api_user(self):
        try:
            user = USERS.get(self.bearer())
        except GitHubDown:
            self.error(503, "github_down")
            return None
        if not user:
            self.error(401, "auth")
        return user

    def api_mine(self):
        user = self.api_user()
        if not user:
            return
        mine = [{"id": s["id"], "title": s["title"],
                 "status": "pending" if s["status"] == "publishing" else s["status"], "reason": s.get("reason", ""),
                 "created": s["created"], "theme_id": s.get("theme_id", "")}
                for s in STORE.all() if s["user_id"] == user["id"]][:50]
        self.json(200, {"login": user["login"], "submissions": mine})

    def api_votes(self):
        """Zahlen für alle; mit gültiger Anmeldung dazu die eigenen Stimmen."""
        out = {"votes": VOTES.all()}
        token = self.bearer()
        if token:
            try:
                user = USERS.get(token)
            except GitHubDown:
                # Zahlen trotzdem zeigen, eigene Stimmen fehlen diesmal. Die App bleibt angemeldet.
                out["github_down"] = True
                self.json(200, out)
                return
            if not user:
                return self.error(401, "auth")
            out["login"] = user["login"]
            out["mine"] = VOTES.mine(user["id"])
        self.json(200, out)

    def api_vote(self):
        """{"theme": Kennung, "vote": 1 | -1 | 0}. Nur angemeldet, nicht gesperrt, Konto alt genug."""
        if not API_RATE.ok(self.client_ip()):
            return self.error(429, "rate")
        raw = self.read_body(4096)
        user = self.api_user()
        if not user:
            return
        if STORE.is_banned(user["id"]):
            return self.error(403, "vote_banned")
        if user["login"].lower() not in CFG.admins and account_days(user) < CFG.min_account_days:
            return self.error(403, "vote_young", CFG.min_account_days)
        if not VOTE_RATE.ok(f"u{user['id']}"):
            return self.error(429, "rate")
        try:
            body = json.loads(raw or b"")
            tid, vote = body["theme"], body["vote"]
        except (ValueError, KeyError, TypeError):
            return self.error(400, "bad_vote")
        if not isinstance(tid, str) or not THEME_ID.match(tid) or vote not in (-1, 0, 1) or isinstance(vote, bool):
            return self.error(400, "bad_vote")
        if not KNOWN.has(tid):
            return self.error(404, "unknown_theme")
        up, down = VOTES.set(tid, user["id"], vote)[:2]
        self.json(200, {"theme": tid, "up": up, "down": down, "mine": vote})

    def api_submit(self):
        if not (CFG.client_id and CFG.bot_token):
            return self.error(409, "off")
        if not SUBMIT_RATE.ok(self.client_ip()):
            return self.error(429, "rate")
        # Erst den ganzen Upload lesen: Wer mitten im Senden abbricht, sieht sonst keinen Grund.
        data = self.read_body(CFG.max_upload)
        if data is None:
            return self.error(413, "size", CFG.max_upload // (1024 * 1024))
        user = self.api_user()
        if not user:
            return
        if STORE.is_banned(user["id"]):
            return self.error(403, "banned")
        if user["login"].lower() not in CFG.admins and account_days(user) < CFG.min_account_days:
            return self.error(403, "young", CFG.min_account_days)
        subs = STORE.all()
        mine = [s for s in subs if s["user_id"] == user["id"]]
        if sum(s["status"] == "pending" for s in mine) >= CFG.max_pending_user:
            return self.error(429, "pending", CFG.max_pending_user)
        day = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).isoformat()
        if sum(s["created"] > day for s in mine) >= CFG.max_per_day:
            return self.error(429, "daily", CFG.max_per_day)
        if sum(s["status"] == "pending" for s in subs) >= CFG.max_pending_total:
            return self.error(429, "full")

        h = lambda k: urllib.parse.unquote(self.headers.get(k, ""))  # noqa: E731
        title = clean(h("X-DE-Title"), 80)
        desc = clean(h("X-DE-Description"), 1000, lines=True)
        tags = [clean(t, 30) for t in re.split(r"[,;]", h("X-DE-Tags")) if t.strip()][:12]
        details = clean_details(h("X-DE-Details"))
        # Kategorie wie in der App (store.rs, CATEGORIES); leer = App leitet sie aus den Tags ab.
        category = h("X-DE-Category")
        if category not in CATEGORIES:
            category = ""
        lic = h("X-DE-License")
        if not title:
            return self.error(400, "title")
        if lic not in LICENSES:
            return self.error(400, "license")
        r = detheme.check(data, SCHEMA)
        if r.errors:
            log("abgelehnt (Prüfung):", user["login"], r.errors[:3])
            return self.error(422, "invalid", details=r.errors[:20])
        meta = r.theme.get("meta") or {}
        canvas = r.theme.get("canvas") or {}
        # Umgewandelt? Die Angabe im Theme zählt, die App schickt sie zusätzlich mit.
        origin = clean(h("X-DE-Origin"), 100) or (clean(meta["origin"], 100) if isinstance(meta.get("origin"), str) else "")
        original = clean(h("X-DE-Original-Author"), 100)
        if origin and not original:
            return self.error(400, "original")
        info = {
            "id": secrets.token_hex(8),
            "status": "pending",
            "created": now_iso(),
            "login": user["login"],
            "user_id": user["id"],
            "title": title,
            "author": user["login"],
            "description": desc,
            "tags": tags,
            "category": category,
            "details": details,
            "license": lic,
            "ported_from": origin,
            "original_author": original if origin else "",
            "display": meta.get("display", "") if isinstance(meta.get("display"), str) else "",
            "width": canvas.get("width", 0),
            "height": canvas.get("height", 0),
            "size": r.size,
            "sha256": r.sha256,
            "notes": r.notes,
            "ip_hash": hashlib.sha256(("de:" + self.client_ip()).encode()).hexdigest()[:16],
        }
        STORE.add(info, data)
        log("eingereicht:", info["id"], user["login"], repr(title), r.size, "Bytes")
        self.json(201, {"id": info["id"], "status": "pending"})

    # ---------- Dashboard
    def static_icon(self):
        try:
            with open(os.path.join(HERE, "static", "icon.png"), "rb") as f:
                data = f.read()
        except OSError:
            return self.send(404, "Nicht gefunden")
        self.send(200, data, "image/png", {"Cache-Control": "public, max-age=86400"})

    def admin_login(self):
        if not (CFG.client_id and CFG.client_secret and CFG.public_url):
            return self.html(400, page("Nicht eingerichtet", "<p>GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET und "
                                       "PUBLIC_URL müssen gesetzt sein.</p>"))
        state = secrets.token_urlsafe(24)
        with SESS_LOCK:
            t = time.time()
            for k in [k for k, v in OAUTH_STATES.items() if v < t]:
                del OAUTH_STATES[k]
            OAUTH_STATES[state] = t + 600
        q = urllib.parse.urlencode({"client_id": CFG.client_id, "redirect_uri": CFG.public_url + "/admin/callback",
                                    "state": state, "allow_signup": "false", "scope": ""})
        self.redirect(f"{CFG.github_web}/login/oauth/authorize?{q}")

    def admin_callback(self, q):
        state, code = (q.get("state") or [""])[0], (q.get("code") or [""])[0]
        with SESS_LOCK:
            ok = OAUTH_STATES.pop(state, 0) > time.time()
        if not ok or not code:
            return self.html(400, page("Fehler", "<p>Anmeldung abgelaufen. <a href='/admin/login'>Neu anmelden</a></p>"))
        # Fehler hier mit 400 beantworten, nicht 5xx: Ein Reverse Proxy ersetzt 5xx-Seiten oft
        # durch seine eigene, dann sieht man den Grund nicht.
        def failed(reason):
            log("Dashboard-Anmeldung fehlgeschlagen:", reason)
            return self.html(400, page("Fehler", "<p>GitHub hat die Anmeldung nicht bestätigt.</p>"
                                       f"<p class='muted'>Grund: <code>{esc(reason)}</code></p>"
                                       "<p><a href='/admin/login'>Neu anmelden</a></p>"))
        try:
            _, tok = http_json("POST", f"{CFG.github_web}/login/oauth/access_token", form={
                "client_id": CFG.client_id, "client_secret": CFG.client_secret, "code": code,
                "redirect_uri": CFG.public_url + "/admin/callback"})
        except (GitHubError, OSError) as e:
            return failed(f"Token-Abfrage: {e}")
        tok = tok if isinstance(tok, dict) else {}
        token = tok.get("access_token", "")
        if not token:
            # GitHub antwortet hier mit 200 und z. B. error=incorrect_client_credentials,
            # bad_verification_code oder redirect_uri_mismatch.
            return failed(str(tok.get("error") or "kein Zugangsschlüssel"))
        try:
            _, u = http_json("GET", CFG.github_api + "/user", token=token)
        except (GitHubError, OSError) as e:
            return failed(f"Konto-Abfrage: {e}")
        if u["login"].lower() not in CFG.admins:
            log("Dashboard verweigert für", u["login"])
            return self.html(403, page("Kein Zugang", "<p>Dieses Konto darf das Dashboard nicht öffnen.</p>"))
        sid = secrets.token_urlsafe(32)
        with SESS_LOCK:
            SESSIONS[sid] = {"sid": sid, "login": u["login"], "csrf": secrets.token_urlsafe(24),
                             "expires": time.time() + 12 * 3600}
        log("Dashboard: angemeldet", u["login"])
        self.redirect("/admin", {"Set-Cookie": f"de_admin={sid}; Max-Age=43200; Path=/; HttpOnly; Secure; SameSite=Lax"})

    def admin_list(self, s, q):
        subs = STORE.all()
        pending = [x for x in subs if x["status"] == "pending"]
        done = [x for x in subs if x["status"] != "pending"]
        n_ok = sum(x["status"] == "approved" for x in done)
        n_bad = sum(x["status"] == "rejected" for x in done)
        view = (q.get("ansicht") or [""])[0]
        frei = STORE.get((q.get("frei") or [""])[0]) if SUB_ID.match((q.get("frei") or [""])[0]) else None
        body = ('<div class="stats">'
                f'<div class="stat"><b>{len(pending)}</b><span>warten auf Prüfung</span></div>'
                f'<div class="stat ok"><b>{n_ok}</b><span>freigegeben</span></div>'
                f'<div class="stat bad"><b>{n_bad}</b><span>abgelehnt</span></div>'
                f'<div class="stat warn"><b>{len(STORE.bans)}</b><span>gesperrte Konten</span></div></div>')
        if frei:
            body += (f'<div class="flash" data-poll="{frei["id"]}"><span class="spin"></span><span class="ft">„{esc(frei["title"])}“ '
                     'wird im Hintergrund veröffentlicht. Du kannst direkt weitermachen.</span></div>')
        if view != "entschieden":
            body += f'<h2>Wartet auf Prüfung <span class="count">{len(pending)}</span></h2>'
            body += ('<div class="grid">' + "".join(sub_card(x) for x in pending) + "</div>") if pending else \
                '<div class="empty"><i>✓</i><b>Alles geprüft</b>Neue Einreichungen erscheinen hier.</div>'
        full = view == "entschieden"
        done.sort(key=lambda x: x.get("decided_at") or x["created"], reverse=True)
        body += (f'<h2>{"Entschieden" if full else "Zuletzt entschieden"} <span class="count">{len(done)}</span></h2>')
        if done:
            body += done_table(done if full else done[:15], full)
            if not full and len(done) > 15:
                body += '<p><a href="/admin?ansicht=entschieden">Alle anzeigen, suchen und sortieren</a></p>'
        else:
            body += '<p class="muted">Noch nichts.</p>'
        if STORE.bans:
            body += (f'<h2>Gesperrte Konten <span class="count">{len(STORE.bans)}</span></h2>'
                     '<table class="list"><tr><th>Konto</th><th>Grund</th><th>Seit</th></tr>' + "".join(
                         f'<tr><td>{esc(b["login"])}</td><td class="muted">{esc(b.get("reason", ""))}</td>'
                         f'<td class="muted">{esc(b["at"][:10])}</td></tr>' for b in STORE.bans.values()) + "</table>")
        self.html(200, page("Theme-Prüfung", body, s, "done" if view == "entschieden" else "list"))

    def admin_detail(self, s, sid):
        sub = STORE.get(sid)
        if not sub:
            return self.send(404, "Nicht gefunden")
        rows = [("Von", f"<a href='https://github.com/{esc(sub['login'])}' rel='noreferrer' target='_blank'>{esc(sub['login'])}</a>"),
                ("Eingereicht", f"{esc(sub['created'][:16].replace('T', ' '))} <span class='muted'>({ago(sub['created'])})</span>"),
                ("Display", f"{esc(sub.get('display') or 'beliebig')} · {sub.get('width')}×{sub.get('height')}"),
                ("Lizenz", esc(sub["license"])), ("Größe", size_text(sub["size"])),
                *([("Umgewandelt aus", esc(sub["ported_from"])),
                   ("Original von", esc(sub.get("original_author", "")))] if sub.get("ported_from") else []),
                ("Stichwörter", esc(", ".join(sub.get("tags", []))) or "<span class='muted'>–</span>"),
                ("Kategorie", esc(sub.get("category", "")) or "<span class='muted'>automatisch</span>"),
                *[(esc(DETAIL_LABELS.get(k, k)), esc(show_values(k, v))) for k, v in sub.get("details", {}).items()],
                ("SHA-256", f"<code>{esc(sub['sha256'][:16])}…</code>")]
        if sub.get("theme_id"):
            rows.append(("Kennung", f"<code>{esc(sub['theme_id'])}</code>"))
        side = ('<div class="box"><h3>Angaben</h3><dl>'
                + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl></div>")
        side += ("<div class='box'><h3>Beschreibung</h3><p class='desc'>"
                 + (esc(sub["description"]) or "<span class='muted'>Keine Beschreibung.</span>") + "</p></div>")
        if sub.get("ported_from"):
            side += ("<div class='callout'>Umgewandeltes Theme. Bitte prüfen, ob „"
                     + esc(sub.get("original_author", "")) + "“ das Teilen erlaubt (z. B. eigenes Werk, "
                     "freie Lizenz des Originals). Bilder und Videos aus Spielen, Anime oder Filmen "
                     "gehören meist nicht dem Theme-Autor.</div>")
        side += "".join(f"<div class='callout'>{esc(n)}</div>" for n in sub.get("notes", []))
        if sub["status"] == "pending":
            c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
            side += edit_box(sub, sid, c)
            side += ('<div class="box"><h3>Entscheidung</h3>'
                     f'<form class="stack" method="post" action="/admin/s/{sid}/approve">{c}'
                     '<label class="check"><input type="checkbox" required> Ich habe Vorschau, alle Dateien und Texte '
                     'angesehen. Nichts Anstößiges, keine fremden Inhalte ohne Erlaubnis.</label>'
                     '<button class="ok wide">Freigeben und veröffentlichen</button></form><hr>'
                     f'<form class="stack" method="post" action="/admin/s/{sid}/reject">{c}'
                     '<textarea name="reason" rows="2" required maxlength="300" '
                     'placeholder="Grund für die Ablehnung (sieht der Einsender)"></textarea>'
                     '<button class="bad wide">Ablehnen</button></form><hr>'
                     '<details class="ban"><summary>Konto sperren …</summary>'
                     f'<form class="stack" method="post" action="/admin/s/{sid}/ban" style="margin-top:10px">{c}'
                     '<input type="text" name="reason" maxlength="300" placeholder="Grund der Sperre">'
                     '<p class="muted small" style="margin:0">Lehnt alle wartenden Themes dieses Kontos ab; '
                     'es kann nichts mehr einreichen.</p>'
                     '<button class="bad wide">Ablehnen und sperren</button></form></details></div>')
        else:
            if sub["status"] == "approved" and sub.get("theme_id"):
                side += edit_box(sub, sid, f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">')
            dec = f"{esc(sub.get('decided_by', ''))} · {esc(sub.get('decided_at', '')[:16].replace('T', ' '))}"
            side += (f"<div class='box'><h3>Entscheidung</h3><p style='margin:0'>"
                     f"<span class='pill {sub['status']}'>{status_text(sub['status'])}</span> <span class='muted'>{dec}</span></p>"
                     + (f"<p class='desc' style='margin-top:8px'>{esc(sub['reason'])}</p>" if sub.get("reason") else "")
                     + "</div>")
        main = ""
        path = STORE.theme_path(sid)
        if os.path.exists(path):
            main += (f'<div class="hero"><img src="/admin/s/{sid}/file?name=preview.png" alt="Vorschau"></div>'
                     '<p class="hint">Das Vorschaubild erzeugt der Einsender selbst. Sieh dir deshalb auch jede Datei '
                     'unten an.</p>')
            with open(path, "rb") as f:
                data = f.read()
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                theme = json.loads(z.read("theme.json").decode("utf-8-sig"))
                assets = [i for i in z.infolist() if i.filename.startswith("assets/") and not i.is_dir()]
            main += f'<h2>Dateien <span class="count">{len(assets)}</span></h2>'
            if assets:
                main += '<div class="assets">'
                for i in assets:
                    ext = i.filename.rsplit(".", 1)[-1].lower()
                    src = f"/admin/s/{sid}/file?name={urllib.parse.quote(i.filename)}"
                    cap = f"<figcaption>{esc(i.filename[7:])} · {size_text(i.file_size)}</figcaption>"
                    if ext in ("png", "jpg", "jpeg", "gif", "webp", "bmp"):
                        media = f'<a href="{src}" target="_blank"><img loading="lazy" src="{src}" alt=""></a>'
                    elif MIME.get(ext, "").startswith("video/"):
                        media = f'<video controls muted preload="metadata" src="{src}"></video>'
                    elif MIME.get(ext, "").startswith("audio/"):
                        media = f'<div class="font" style="font-size:40px">♪</div><audio controls preload="none" src="{src}"></audio>'
                    else:
                        media = '<div class="font">Aa</div>'
                    main += f"<figure>{media}{cap}</figure>"
                main += "</div>"
            else:
                main += '<p class="muted">Keine Bilder, Videos, Töne oder Schriften.</p>'
            texts = theme_texts(theme)
            main += f'<h2>Texte im Theme <span class="count">{len(texts)}</span></h2>'
            main += ('<div class="box"><ul class="texts">' + "".join(
                f"<li><code>{esc(w)}</code>{esc(t)}</li>" for w, t in texts) + "</ul></div>") if texts else \
                '<p class="muted">Keine.</p>'
            main += (f"<details><summary>theme.json anzeigen</summary>"
                     f"<pre>{esc(json.dumps(theme, indent=2, ensure_ascii=False))}</pre></details>")
        else:
            main += ('<div class="empty"><b>Datei nicht mehr auf dem Server</b>Nach einer Entscheidung wird die '
                     'hochgeladene Datei gelöscht.' + (f' Freigegebene Themes liegen im <a href="https://github.com/'
                                                       f'{esc(CFG.repo)}" target="_blank">Repository</a>.'
                                                       if sub["status"] == "approved" else "") + '</div>')
        body = (f'<a class="back" href="/admin">← Übersicht</a><div class="titlebar"><h1>{esc(sub["title"])}</h1>'
                f'<span class="pill {sub["status"]}">{status_text(sub["status"])}</span></div>'
                f'<div class="layout"><div>{main}</div><aside class="side">{side}</aside></div>')
        self.html(200, page(sub["title"], body, s))

    def admin_file(self, sid, name):
        sub = STORE.get(sid)
        path = STORE.theme_path(sid)
        if not sub or not os.path.exists(path) or not (name == "preview.png" or detheme.SAFE_ASSET.match(name)):
            return self.send(404, "Nicht gefunden")
        ext = name.rsplit(".", 1)[-1].lower()
        ctype = MIME.get(ext)
        if not ctype:
            return self.send(404, "Nicht gefunden")
        try:
            with zipfile.ZipFile(path) as z:
                data = z.read(name)
        except KeyError:
            return self.send(404, "Nicht gefunden")
        h = {"Content-Security-Policy": "default-src 'none'; sandbox", "Accept-Ranges": "bytes",
             "Content-Disposition": "inline"}
        rng = re.match(r"^bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if rng and (rng.group(1) or rng.group(2)):
            n = len(data)
            if rng.group(1):
                a = int(rng.group(1))
                b = min(int(rng.group(2)) if rng.group(2) else n - 1, n - 1)
            else:
                a, b = max(0, n - int(rng.group(2))), n - 1
            if a > b or a >= n:
                return self.send(416, b"", headers={"Content-Range": f"bytes */{n}"})
            h["Content-Range"] = f"bytes {a}-{b}/{n}"
            return self.send(206, data[a:b + 1], ctype, h)
        self.send(200, data, ctype, h)

    def admin_edit(self, s, sid, f):
        """Angaben vor der Freigabe ändern (Titel, Kategorie, Stichwörter, Antworten)."""
        sub = STORE.get(sid)
        live = bool(sub and sub["status"] == "approved" and sub.get("theme_id"))
        if not sub or (sub["status"] != "pending" and not live):
            return self.redirect(f"/admin/s/{sid}")
        sub = dict(sub)
        title = clean(f.get("title", ""), 80)
        if title:
            sub["title"] = title
        sub["description"] = clean(f.get("description", ""), 1000, lines=True)
        sub["tags"] = [clean(t, 30) for t in re.split(r"[,;]", f.get("tags", "")) if t.strip()][:12]
        cat = f.get("category", "")
        sub["category"] = cat if cat in CATEGORIES else ""
        keys = QUESTIONS.get(sub["category"], []) + ["color", "accent"]
        sub["details"] = clean_details(json.dumps({k: f.get("d_" + k, "") for k in keys}))
        if live:
            try:
                update_meta(sub, s["login"])
            except (GitHubError, OSError, KeyError, ValueError) as e:
                log("Katalog-Änderung fehlgeschlagen:", sid, e)
                return self.html(409, page("Fehler", f"<p>Ändern im Katalog ging nicht: {esc(e)}</p>"
                                                     f"<p><a href='/admin/s/{sid}'>Zurück</a></p>", s))
        STORE.save(sub)
        log("Angaben geändert:", sid, "von", s["login"])
        self.redirect(f"/admin/s/{sid}?gespeichert=1")

    def admin_action(self, s, sid, action, f):
        sub = STORE.get(sid)
        if not sub or sub["status"] != "pending":
            return self.redirect(f"/admin/s/{sid}")
        reason = clean(f.get("reason", ""), 300)
        if action == "approve":
            # Sofort zurück zur Übersicht; GitHub braucht oft einige Sekunden.
            sub.update(status="publishing", decided_by=s["login"], decided_at=now_iso())
            STORE.save(sub)
            threading.Thread(target=publish_bg, args=(sid, s["login"]), daemon=True).start()
            return self.redirect(f"/admin?frei={sid}")
        else:
            if action == "reject" and not reason:
                return self.redirect(f"/admin/s/{sid}")
            sub.update(status="rejected", reason=reason or "Gesperrt")
            if action == "ban":
                STORE.ban({"id": sub["user_id"], "login": sub["login"]}, s["login"], reason)
                for other in STORE.all():
                    if other["user_id"] == sub["user_id"] and other["status"] == "pending" and other["id"] != sid:
                        other.update(status="rejected", reason="Konto gesperrt", decided_by=s["login"], decided_at=now_iso())
                        STORE.save(other)
                        STORE.drop_file(other["id"])
            log("abgelehnt:" if action == "reject" else "gesperrt:", sid, sub["login"], "von", s["login"])
        sub.update(decided_by=s["login"], decided_at=now_iso())
        STORE.save(sub)
        STORE.drop_file(sid)
        self.redirect("/admin")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """Abgebrochene Verbindungen (Browser schließt, Scanner, Zeitüberschreitung) sind normal
        und kommen ohne Stacktrace ins Protokoll; alles andere wie gewohnt."""
        err = sys.exc_info()[1]
        if isinstance(err, (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def main():
    global STORE, VOTES
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    STORE = Store(CFG.data)
    VOTES = Votes(CFG.data)
    for x in STORE.all():
        if x["status"] == "publishing":
            log("Freigabe unterbrochen (Neustart), wartet wieder:", x["id"])
            for k in ("decided_by", "decided_at"):
                x.pop(k, None)
            x["status"] = "pending"
            STORE.save(x)
    if ENV_LOADED:
        log(f"{ENV_LOADED} Einstellungen aus {ENV_FILE} gelesen")
    missing = [n for n, v in (("GITHUB_CLIENT_ID", CFG.client_id), ("GITHUB_CLIENT_SECRET", CFG.client_secret),
                              ("GITHUB_BOT_TOKEN", CFG.bot_token), ("PUBLIC_URL", CFG.public_url)) if not v]
    if missing:
        log("Achtung, nicht gesetzt:", ", ".join(missing), "– Teilen oder Dashboard gehen dann nicht.")
    try:
        import jsonschema  # noqa: F401,PLC0415
    except ImportError:
        log("Achtung: jsonschema fehlt, theme.json wird nicht gegen das Schema geprüft.")
    srv = Server((CFG.host, CFG.port), Handler)
    log(f"Display Engine Share {VERSION} hört auf {CFG.host}:{CFG.port}, Repo {CFG.repo}, "
        f"Daten in {CFG.data}, {sum(s['status'] == 'pending' for s in STORE.all())} wartend")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
