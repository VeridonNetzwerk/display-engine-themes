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
import ipaddress
import html
import http.client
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
import rules as ruleslib  # noqa: E402
import slim as slimlib  # noqa: E402
import terms as termslib  # noqa: E402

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


def webhook(url):
    """Nur echte Discord-Webhook-Adressen; alles andere wird ignoriert. Die Adresse ist geheim und
    steht deshalb nie im Protokoll."""
    if url and not re.match(r"^https://(discord\.com|discordapp\.com)/api/webhooks/\d+/[\w-]+$", url):
        print("Achtung: ein DISCORD_WEBHOOK_* ist keine discord.com/api/webhooks-Adresse und wird ignoriert",
              file=sys.stderr)
        return ""
    return url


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
        # Schlüssel des Prüf-Workers (tools/worker.py); leer: kein Zugang.
        self.worker_key = env("WORKER_KEY")
        if self.worker_key and len(self.worker_key) < 40:
            print("Achtung: WORKER_KEY ist kürzer als 40 Zeichen und wird ignoriert", file=sys.stderr)
            self.worker_key = ""
        # Themes und Vorschaubilder nicht im Container behalten. Von selbst an unter Pterodactyl.
        self.slim = env("SLIM_CHECKOUT", "1" if env("P_SERVER_UUID") else "0") == "1"
        self.github_api = env("GITHUB_API", "https://api.github.com")
        self.github_web = env("GITHUB_WEB", "https://github.com")
        # Discord: neue und geänderte Themes in einen Kanal, Meldungen in einen anderen.
        self.discord_themes = webhook(env("DISCORD_WEBHOOK_THEMES"))
        self.discord_reports = webhook(env("DISCORD_WEBHOOK_REPORTS"))


CFG = Config()
# Eine Lizenz für alle Themes: nutzen, ändern, weitergeben, Urheber nennen.
# Feste Kategorien, gleiche Kennungen wie in der App.
CATEGORIES = {"gaming", "anime", "scifi", "film", "music", "seasonal", "monitor", "minimal", "nature", "vehicles",
              "abstract", "other"}
# Höchstens so viele Kategorien je Theme (wie MAX_CATEGORIES in store.rs).
MAX_CATEGORIES = 3
LICENSES = ["CC-BY-4.0"]
# Fragebogen beim Teilen, gleiche Schlüssel wie in der App (store.rs, QUESTIONS und COLORS).
DETAIL_KEYS = {"language", "game", "anime", "character", "franchise", "hardware", "style", "motif", "brand", "model",
               "subject", "artist", "occasion", "color", "accent"}
COLORS = {"black", "white", "red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink", "magenta", "brown",
          "gray", "gold", "silver", "beige", "colorful"}
# Fragen je Kategorie (wie QUESTIONS in store.rs); dazu bei allen „color“.
QUESTIONS = {"gaming": ["game", "character"], "anime": ["anime", "character"],
             "scifi": ["franchise", "character"], "monitor": ["hardware"], "minimal": ["style"],
             "nature": ["motif"], "vehicles": ["brand", "model"], "abstract": ["style"],
             "film": ["franchise", "character"], "music": ["artist"], "seasonal": ["occasion"],
             "other": ["subject"]}
DETAIL_LABELS = {"game": "Spiel", "anime": "Anime", "character": "Figur / Objekt", "franchise": "Reihe",
                 "hardware": "Hardware", "style": "Stil", "motif": "Motiv", "brand": "Marke",
                 "model": "Modell", "subject": "Thema", "artist": "Künstler", "occasion": "Anlass",
                 "color": "Hauptfarben",
                 "accent": "Akzentfarben", "language": "Sprache"}
# Fragen, die es bei jeder Kategorie gibt.
COMMON_KEYS = ["language", "color", "accent"]
CATEGORY_LABELS = {"gaming": "Gaming", "anime": "Anime", "scifi": "Sci-Fi", "film": "Film & Serien",
                   "music": "Musik", "seasonal": "Saisonal", "monitor": "Systemmonitor",
                   "minimal": "Minimal", "nature": "Natur", "vehicles": "Fahrzeuge", "abstract": "Abstrakt",
                   "other": "Sonstiges"}


def clean_categories(values):
    """Bekannte Kategorien in Reihenfolge, ohne doppelte, höchstens MAX_CATEGORIES;
    „Sonstiges“ nur allein."""
    out = []
    for c in values:
        c = (c or "").strip()
        if c in CATEGORIES and c not in out:
            out.append(c)
    if len(out) > 1:
        out = [c for c in out if c != "other"]
    return out[:MAX_CATEGORIES]


def cats_of(sub):
    """Kategorien einer Einreichung (ältere haben nur „category“)."""
    return clean_categories(sub.get("categories") or [sub.get("category", "")])


def cats_text(sub, empty="automatisch"):
    return ", ".join(CATEGORY_LABELS[c] for c in cats_of(sub)) or empty


def questions_of(cats):
    """Fragen aller Kategorien, jede einmal."""
    keys = []
    for c in cats:
        keys += [k for k in QUESTIONS.get(c, []) if k not in keys]
    return keys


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
    "bad_report": ("Ungültige Meldung.", "Invalid report."),
    "report_text": ("Bitte beschreibe kurz, was nicht stimmt.", "Please describe briefly what is wrong."),
    "report_banned": ("Dein Konto darf gerade nichts melden.", "Your account may not report anything right now."),
    "report_full": ("Gerade liegen zu viele Meldungen vor. Versuch es später noch einmal.",
                    "There are too many open reports right now. Please try again later."),
}

# Gründe für „Theme melden“ (gleiche Schlüssel wie in der App).
REPORT_REASONS = {"copyright": "Fremde Inhalte / Urheberrecht", "offensive": "Anstößig oder beleidigend",
                  "broken": "Funktioniert nicht", "spam": "Spam oder Werbung", "other": "Etwas anderes"}

# Sperrdauern im Dashboard: (Schlüssel, Text, Sekunden; 0 = dauerhaft).
BAN_TIMES = [("1h", "1 Stunde", 3600), ("1d", "1 Tag", 86400), ("7d", "1 Woche", 7 * 86400),
             ("30d", "30 Tage", 30 * 86400), ("perm", "Dauerhaft", 0)]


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

    @staticmethod
    def ban_active(b):
        """Eine Sperre gilt bis `until` (ISO, UTC); ohne `until` dauerhaft."""
        return bool(b) and (not b.get("until") or b["until"] > now_iso())

    def is_banned(self, user_id):
        return self.ban_active(self.bans.get(str(user_id)))

    def active_bans(self):
        with self.lock:
            return [(uid, b) for uid, b in self.bans.items() if self.ban_active(b)]

    def ban(self, user, by, reason, seconds=0):
        until = ""
        if seconds:
            until = (datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
                     + datetime.timedelta(seconds=seconds)).isoformat()
        with self.lock:
            self.bans[str(user["id"])] = {"login": user["login"], "by": by, "reason": reason, "at": now_iso(),
                                          "until": until}
            self._write(self.bans_path, json.dumps(self.bans, indent=2, ensure_ascii=False))

    def unban(self, user_id):
        with self.lock:
            b = self.bans.pop(str(user_id), None)
            self._write(self.bans_path, json.dumps(self.bans, indent=2, ensure_ascii=False))
            return b


class Reports:
    """Meldungen aus „Entdecken“ unter DATA_DIR/reports.json. Status: open, done (erledigt,
    Theme bleibt) oder removed (Theme entfernt)."""

    def __init__(self, root):
        self.path = os.path.join(root, "reports.json")
        self.lock = threading.Lock()
        self.items = []
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.items = json.load(f)

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(self.items, indent=2, ensure_ascii=False))
        os.replace(tmp, self.path)

    def add(self, item):
        with self.lock:
            self.items.append(item)
            self._save()

    def all(self):
        with self.lock:
            return sorted((dict(r) for r in self.items), key=lambda r: r["at"], reverse=True)

    def open(self):
        return [r for r in self.all() if r["status"] == "open"]

    def close_theme(self, tid, by, status, note=""):
        """Alle offenen Meldungen eines Themes abschließen; gibt die Anzahl zurück."""
        n = 0
        with self.lock:
            for r in self.items:
                if r["theme"] == tid and r["status"] == "open":
                    r.update(status=status, handled_by=by, handled_at=now_iso(), note=note)
                    n += 1
            self._save()
        return n


class DisplayReports:
    """Antworten auf „Sieht auf deinem Display alles richtig aus?“ unter DATA_DIR/displays.json."""
    # Antworten markieren nichts von selbst als geprüft; das entscheidet nur, wer das Dashboard liest.
    ENOUGH = 3  # so viele Antworten je Modell, dann fragt die App nicht mehr
    PER_ADDRESS = 3  # so viele Modelle darf eine Adresse melden; mehr Displays hat kaum jemand
    LIMIT = 2000

    def __init__(self, root):
        self.path = os.path.join(root, "displays.json")
        self.lock = threading.Lock()
        self.items = []
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.items = json.load(f)

    def all(self):
        with self.lock:
            return list(self.items)

    def ask(self, model):
        return sum(r["model"] == model for r in self.all()) < self.ENOUGH

    def add(self, item):
        """False bei voller Liste, zweiter Antwort zum Modell oder zu vielen Modellen je Adresse."""
        with self.lock:
            mine = [r["model"] for r in self.items if r["ip_hash"] == item["ip_hash"]]
            if len(self.items) >= self.LIMIT or item["model"] in mine or len(mine) >= self.PER_ADDRESS:
                return False
            self.items.append(item)
            self._save()
            return True

    def drop(self, model):
        """Antworten zu einem Modell verwerfen (Unfug); die App fragt dann wieder."""
        with self.lock:
            self.items = [r for r in self.items if r["model"] != model]
            self._save()

    def _save(self):
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(self.items, indent=2, ensure_ascii=False))
            os.replace(tmp, self.path)


def address_key(ip):
    """Gehashte Adresse; bei IPv6 zählt das /64-Netz, sonst hätte jeder beliebig viele."""
    if ":" in ip:
        try:
            ip = str(ipaddress.ip_network(ip.split("%")[0] + "/64", strict=False).network_address)
        except ValueError:
            pass
    return hashlib.sha256(("de:" + ip).encode()).hexdigest()[:16]


MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,59}$")
DISPLAY_FIELDS = ("vendor", "name", "family", "usb", "firmware", "framebuffer", "rotation", "app", "os")


# Fassung der Prüfung (wie VERSION in tools/worker.py). Höher: alte Berichte gelten nicht mehr.
AI_VERSION = 2


class AiReports:
    """Berichte des Prüf-Workers in DATA_DIR/ai.json: Auftrag → {sha256, at, findings}. Auftrag ist
    „s-<Einreichung>“ oder „p-<Kennung>“. Ein Bericht gilt nur für genau diese Datei."""

    def __init__(self, root):
        self.path = os.path.join(root, "ai.json")
        self.lock = threading.Lock()
        self.data = {}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)

    def get(self, job, sha):
        with self.lock:
            r = self.data.get(job)
            # Berichte älterer Worker zählen nicht mehr: alles wird neu geprüft.
            return r if r and r.get("sha256") == sha and r.get("v") == AI_VERSION else None

    def suggestions(self):
        with self.lock:
            return {k: list(r["suggestions"]) for k, r in self.data.items()
                    if r.get("v") == AI_VERSION and r.get("suggestions")}

    def questions(self):
        with self.lock:
            return {k: list(r["questions"]) for k, r in self.data.items()
                    if r.get("v") == AI_VERSION and r.get("questions")}

    def drop_question(self, job, i):
        with self.lock:
            asked = (self.data.get(job) or {}).get("questions") or []
            if 0 <= i < len(asked):
                del asked[i]
                self._write()

    def drop_suggestions(self, job):
        with self.lock:
            if job in self.data:
                self.data[job].pop("suggestions", None)
                self._write()

    def _write(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def put(self, job, sha, found, keep, suggestions=(), version=None, questions=()):
        with self.lock:
            self.data = {k: v for k, v in self.data.items() if k in keep}
            self.data[job] = {"sha256": sha, "at": now_iso(), "findings": found, "v": version,
                              "suggestions": list(suggestions), "questions": list(questions)}
            self._write()


def worker_jobs():
    """Was der Worker ansehen darf: wartende Einreichungen (älteste zuerst), dann veröffentlichte
    Themes. [(Auftrag, Angaben)]"""
    out = [("s-" + s["id"], s) for s in reversed(STORE.all())
           if s["status"] == "pending" and os.path.exists(STORE.theme_path(s["id"]))]
    return out + [("p-" + e["id"], e) for e in published_cached() if THEME_ID.match(e.get("id", ""))]


def job_data(job, entry):
    """Theme-Datei eines Auftrags, None wenn GitHub sie gerade nicht liefert."""
    if job.startswith("p-"):
        return published_theme(entry)
    with open(STORE.theme_path(entry["id"]), "rb") as f:
        return f.read()


def published_theme(entry):
    """Datei eines veröffentlichten Themes: aus dem Checkout, sonst von GitHub. Nur mit der
    Prüfsumme aus dem Katalog."""
    tid, want = entry.get("id", ""), entry.get("sha256", "")
    if not THEME_ID.match(tid) or not want:
        return None
    data = None
    try:
        with open(os.path.join(ROOT, "themes", f"{tid}.detheme"), "rb") as f:
            data = f.read()
    except OSError:
        pass
    if data is None or hashlib.sha256(data).hexdigest() != want:
        limit = 64 * 1024 * 1024
        try:
            with urllib.request.urlopen(raw_url(f"themes/{tid}.detheme"), timeout=60) as r:
                data = r.read(limit + 1)
        except (OSError, ValueError, http.client.HTTPException) as e:
            log("Theme nicht ladbar:", tid, type(e).__name__)
            return None
    return data if hashlib.sha256(data).hexdigest() == want else None


class Extracts:
    """Kleine Auszüge veröffentlichter Themes in DATA_DIR/katalog/<Kennung>.json: theme.json,
    Schriftnamen und Fingerabdruck. Damit laufen Regeln und Duplikat-Suche ohne die großen Dateien."""

    def __init__(self, root):
        self.dir = os.path.join(root, "katalog")
        os.makedirs(self.dir, exist_ok=True)
        self.fps = {}

    def fp(self, entry):
        """Fingerabdruck, im Speicher gemerkt: Die Übersicht fragt ihn je Einreichung für alle Themes."""
        key = (entry.get("id"), entry.get("sha256"))
        if key not in self.fps:
            x = self.get(entry)
            if not x:
                return None
            self.fps[key] = x.get("fp")
        return self.fps[key]

    def get(self, entry):
        """Auszug zur aktuellen Fassung oder None."""
        try:
            with open(os.path.join(self.dir, f"{entry['id']}.json"), encoding="utf-8") as f:
                x = json.load(f)
            return x if x.get("sha256") == entry.get("sha256") else None
        except (OSError, ValueError, KeyError):
            return None

    def put(self, entry, data):
        try:
            theme, fonts = ruleslib.extract(data)
        except Exception as e:  # noqa: BLE001 - als kaputt merken, sonst lädt er es ewig neu
            theme, fonts = None, [["", type(e).__name__]]
        path = os.path.join(self.dir, f"{entry['id']}.json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"sha256": entry["sha256"], "fp": theme_fingerprint(data), "theme": theme, "fonts": fonts},
                      f, ensure_ascii=False, separators=(",", ":"))
        os.replace(path + ".tmp", path)

    def fill(self):
        """Fehlende Auszüge anlegen, Auszüge entfernter Themes löschen. Gibt, wie viele noch fehlen."""
        entries = [e for e in published_entries() if THEME_ID.match(e.get("id", "")) and e.get("sha256")]
        missing = 0
        for e in entries:
            if not self.get(e):
                data = published_theme(e)
                if data is None:
                    missing += 1
                else:
                    self.put(e, data)
        if entries:
            keep = {f"{e['id']}.json" for e in entries}
            for n in os.listdir(self.dir):
                if n not in keep:
                    os.remove(os.path.join(self.dir, n))
        return missing


def disk_report(root):
    """Ein Satz fürs Protokoll: welche Ordner wie viel Platz belegen."""
    sizes = {}
    for d, _, files in os.walk(root):
        top = os.path.relpath(d, root).split(os.sep)[0]
        for f in files:
            try:
                sizes[top] = sizes.get(top, 0) + os.path.getsize(os.path.join(d, f))
            except OSError:
                pass
    big = sorted(sizes.items(), key=lambda x: -x[1])[:6]
    parts = ", ".join(f"{'Dateien im Hauptordner' if k == '.' else k} {v / 1e6:.0f} MB" for k, v in big)
    return f"{sum(sizes.values()) / 1e6:.0f} MB ({parts})"


def catalog_loop():
    """Im Hintergrund: erst Auszüge anlegen (noch aus den lokalen Dateien), dann den Ordner
    schlank machen, danach jede Viertelstunde nach neuen Themes sehen."""
    first = True
    while True:
        try:
            missing = EXTRACTS.fill()
            if first and CFG.slim:
                log("Speicherplatz:", slimlib.slim(ROOT, CFG.branch))
            if first:
                log("Belegt:", disk_report(ROOT))
            first = False
            if missing:
                log(missing, "Themes ließen sich noch nicht für die Katalog-Prüfung laden")
        except Exception as e:  # noqa: BLE001 - die Prüfung ist Beiwerk, der Server läuft weiter
            log("Katalog-Pflege:", type(e).__name__, e)
            first = False
        time.sleep(900)


# Nur diese Angaben gehen an den Worker: kein Konto, keine IP.
WORKER_FIELDS = ("title", "description", "tags", "categories", "details")


def clean_suggestions(raw):
    """Vorschläge des Workers: {"field", "value"}; nur bekannte Felder und Werte."""
    out = []
    for x in raw if isinstance(raw, list) else []:
        if not isinstance(x, dict) or not isinstance(x.get("value"), str):
            continue
        field, value = x.get("field"), clean(x["value"], 200)
        if field == "tags":
            value = ", ".join([clean(t, 30) for t in value.split(",") if t.strip()][:8])
        elif field == "category":
            value = ", ".join(clean_categories([c.strip() for c in value.split(",")]))
        elif field in DETAIL_KEYS:
            value = clean_details(json.dumps({field: value})).get(field, "")
            if field in ("color", "accent"):  # nur Farben, die jeder kennt
                value = ", ".join(v for v in detail_values(value) if v in COLOR_DE)
            elif field == "language":
                value = ", ".join(v for v in detail_values(value) if v in ruleslib.LANG_NAMES)
        else:
            continue
        if value:
            out.append({"field": field, "value": value})
    return out[:10]


def clean_questions(raw):
    """Rückfragen des Workers: {"field", "text", "options"}; nur bekannte Felder."""
    out = []
    for x in raw if isinstance(raw, list) else []:
        if not isinstance(x, dict) or not isinstance(x.get("text"), str) or not clean(x["text"], 200):
            continue
        field = x.get("field")
        if field not in DETAIL_KEYS and field not in ("tags", "category"):
            continue
        options = [clean(o, 60) for o in x.get("options") or [] if isinstance(o, str)]
        out.append({"field": field, "text": clean(x["text"], 200), "options": [o for o in options if o][:4]})
    return out[:3]


def current_value(sub, field):
    if field == "tags":
        return ", ".join(sub.get("tags") or [])
    if field == "category":
        return ", ".join(cats_of(sub))
    return (sub.get("details") or {}).get(field, "")


def apply_suggestions(sub, chosen):
    for x in chosen:
        field, value = x["field"], x["value"]
        if field == "tags":
            sub["tags"] = [t.strip() for t in value.split(",") if t.strip()]
        elif field == "category":
            sub["categories"] = clean_categories(value.split(", "))
            sub["category"] = sub["categories"][0] if sub["categories"] else ""
        else:
            sub["details"] = dict(sub.get("details") or {}, **{field: value})


def clean_findings(raw):
    """Befunde des Workers: nur bekannte Stufen, kurze Texte. None: ungültig."""
    if not isinstance(raw, list) or len(raw) > 20:
        return None
    out = []
    for f in raw:
        if not isinstance(f, dict) or f.get("level") not in (ruleslib.PROBLEM, ruleslib.UNSURE) \
                or not isinstance(f.get("text"), str) or not clean(f["text"], 400):
            return None
        code = f.get("code") if isinstance(f.get("code"), str) and re.match(r"^[a-z-]{1,30}$", f["code"]) else "ai"
        out.append(ruleslib.finding(f["level"], code, clean(f["text"], 400)))
    return out


STORE = None
REPORTS = None
DISPLAYS = None
AI_REPORTS = None
EXTRACTS = None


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
                # Nur Abgelaufenes vergessen, dann die ältesten: Mit vielen Adressen ließen sich
                # sonst alle Zähler auf null setzen.
                self.hits = {k: x for k, x in self.hits.items() if x and x[-1] > t - 3600}
                for k in sorted(self.hits, key=lambda k: self.hits[k][-1])[:max(0, len(self.hits) - 15000)]:
                    del self.hits[k]
            return True


SUBMIT_RATE = RateLimit(30)
WORKER_FAILS = RateLimit(20)
# Ein Upload braucht ausgepackt bis zu 96 MB Arbeitsspeicher.
UPLOADS = threading.BoundedSemaphore(2)
API_RATE = RateLimit(600)
VOTE_RATE = RateLimit(300)
REPORT_RATE = RateLimit(20)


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
            elif k == "language" and x:
                x = ruleslib.language_key(x)
            if not x or fold(x) in seen:
                continue
            seen.add(fold(x))
            vals.append(x)
        if vals:
            out[k] = ", ".join(vals[:MAX_VALUES])
    return dict(list(out.items())[:10])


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


class Stats:
    """Anonyme Zahlen in DATA_DIR/stats.json: Theme → {"d": [...], "f": [...]} mit gekürzten
    Hashes zufälliger Installations-Kennungen (kein Konto, keine IP). Jede Installation zählt je
    Theme einmal als Download und höchstens einmal als Favorit."""

    def __init__(self, root):
        self.path = os.path.join(root, "stats.json")
        self.lock = threading.Lock()
        self.data = {}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)

    def all(self):
        with self.lock:
            return {tid: [len(v.get("d", [])), len(v.get("f", []))] for tid, v in self.data.items()}

    def get(self, tid):
        with self.lock:
            v = self.data.get(tid, {})
            return len(v.get("d", [])), len(v.get("f", []))

    def event(self, tid, event, client):
        who = hashlib.sha256(("de-stats:" + client).encode()).hexdigest()[:16]
        with self.lock:
            v = self.data.setdefault(tid, {"d": [], "f": []})
            key = "d" if event == "download" else "f"
            have = who in v[key]
            if event in ("download", "fav") and not have:
                v[key].append(who)
            elif event == "unfav" and have:
                v[key].remove(who)
            else:
                return False
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
            return True


STATS = None
STATS_RATE = RateLimit(300)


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
            if isinstance(e, dict):  # neuer als der Checkout vom letzten Start
                entries[e.get("id", "")] = e
    except (GitHubError, OSError, ValueError):
        pass
    return list(entries.values())


_PUBLISHED = {"t": 0.0, "v": []}


def published_cached(max_age=120):
    """published_entries(), höchstens alle zwei Minuten neu (die Übersicht lädt oft)."""
    if time.time() - _PUBLISHED["t"] > max_age:
        _PUBLISHED["v"] = published_entries()
        _PUBLISHED["t"] = time.time()
    return _PUBLISHED["v"]


def fork_of(meta, entries):
    """Vorbild eines Forks aus meta.fork_of. Gibt es die Kennung in „Entdecken“, zählen Titel
    und Urheber von dort (nicht die Angaben im Theme); sonst bleibt nur der genannte Name."""
    f = meta.get("fork_of") if isinstance(meta, dict) else None
    if not isinstance(f, dict):
        return None
    tid = f.get("id") if isinstance(f.get("id"), str) else ""
    e = next((x for x in entries if tid and x.get("id") == tid), None)
    if e:
        return {"id": tid, "title": clean(e.get("title", ""), 200), "author": clean(e.get("author", ""), 100)}
    name = clean(f.get("name", ""), 200) if isinstance(f.get("name"), str) else ""
    author = clean(f.get("author", ""), 100) if isinstance(f.get("author"), str) else ""
    return {"id": "", "title": name, "author": author} if name else None


def news_of(sub, entries):
    """Was die Einreichung neu einführt: Kategorien ohne veröffentlichtes Theme und Antworten,
    die es noch bei keinem Theme gibt (z. B. ein neues Spiel). [(Art, Text)]"""
    used = set()
    for e in entries:
        used.update(cats_of(e))
    out = [("Neue Kategorie", CATEGORY_LABELS[c]) for c in cats_of(sub) if c not in used]
    known = existing_answers(entries)
    for k, v in (sub.get("details") or {}).items():
        if k in COMMON_KEYS or not isinstance(v, str):
            continue
        for x in detail_values(v):
            if fold(x) not in known.get(k, {}):
                out.append((f"Neu: {DETAIL_LABELS.get(k, k)}", x))
    return out


def theme_fingerprint(data):
    """Inhalt eines Themes ohne Vorschaubilder und ohne „meta“ (Name, Autor): gleich, wenn
    jemand dasselbe Theme nur umbenannt oder neu gepackt noch einmal einreicht. None: kaputt."""
    try:
        h = hashlib.sha256()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in sorted(z.namelist()):
                if name in ("preview.png", "preview.gif") or name.endswith("/"):
                    continue
                raw = z.read(name)
                if name == "theme.json":
                    t = json.loads(raw.decode("utf-8"))
                    t.pop("meta", None)
                    raw = json.dumps(t, sort_keys=True, separators=(",", ":")).encode()
                h.update(name.encode() + b"\0" + hashlib.sha256(raw).digest())
        return h.hexdigest()
    except (zipfile.BadZipFile, OSError, ValueError, KeyError, UnicodeDecodeError):
        return None


_FP_CACHE = {}


def file_fingerprint(path):
    """theme_fingerprint einer Datei, zwischengespeichert nach Pfad und Änderungszeit."""
    try:
        key = (path, os.path.getmtime(path))
    except OSError:
        return None
    if key not in _FP_CACHE:
        if len(_FP_CACHE) > 5000:
            _FP_CACHE.clear()
        with open(path, "rb") as f:
            _FP_CACHE[key] = theme_fingerprint(f.read())
    return _FP_CACHE[key]


def duplicates_of(sub, subs):
    """Gleiche Themes: veröffentlichte (themes/ im Checkout) und andere Einreichungen, die
    noch eine Datei haben. [(Text, Link)]"""
    fp = file_fingerprint(STORE.theme_path(sub["id"]))
    if not fp:
        return []
    out = []
    for e in published_cached():
        if THEME_ID.match(e.get("id", "")) and EXTRACTS.fp(e) == fp:
            out.append((f"veröffentlicht als „{e['id']}“", ""))
    for x in subs:
        if x["id"] != sub["id"] and x["status"] in ("pending", "approved", "publishing") \
                and file_fingerprint(STORE.theme_path(x["id"])) == fp:
            # Schon über themes/ gefunden? Dann nicht doppelt nennen.
            if x.get("theme_id") and any(x["theme_id"] in t for t, _ in out):
                continue
            out.append((f"„{x['title']}“ von {x['login']} ({status_text(x['status'])})", f"/admin/s/{x['id']}"))
    return out


_RULES_CACHE = {}


def rule_findings(path, entry):
    """Befunde der festen Regeln (tools/rules.py), zwischengespeichert nach Datei und Angaben."""
    try:
        key = (path, os.path.getmtime(path), hashlib.sha256(json.dumps(
            [entry.get(k) for k in ("title", "tags", "category", "categories", "details", "description",
                                    "ported_from", "original_author")], sort_keys=True).encode()).hexdigest())
    except OSError:
        return None
    if key not in _RULES_CACHE:
        if len(_RULES_CACHE) > 5000:
            _RULES_CACHE.clear()
        with open(path, "rb") as f:
            _RULES_CACHE[key] = ruleslib.check(f.read(), entry)
    return _RULES_CACHE[key]


def catalog_findings(entry):
    """Befunde der festen Regeln für ein veröffentlichtes Theme; None: Auszug fehlt noch."""
    x = EXTRACTS.get(entry)
    if not x:
        return None
    if x["theme"] is None:
        return [ruleslib.finding(ruleslib.PROBLEM, "broken", f"Theme ließ sich nicht prüfen ({x['fonts'][0][1]}).")]
    return ruleslib.check_extract(lambda: (x["theme"], x["fonts"]), entry)


def verdict(found):
    """(CSS-Klasse, Text) der Gesamteinschätzung."""
    if any(f["level"] == ruleslib.PROBLEM for f in found):
        return "rejected", "Problem"
    return ("warn", "Warnung") if found else ("approved", "Regeln: passt")


def verdict_pill(found):
    """Probleme (rot) und Warnungen (gelb) getrennt gezählt; ohne Befund grün."""
    if found is None:
        return ""
    groups = [("rejected", "Problem", [f for f in found if f["level"] == ruleslib.PROBLEM]),
              ("warn", "Warnung", [f for f in found if f["level"] != ruleslib.PROBLEM])]
    tip = lambda fs: esc("\n".join(f["text"] for f in fs))
    return "".join(f'<span class="pill {cls}" title="{tip(fs)}">{text} ({len(fs)})</span>'
                   for cls, text, fs in groups if fs) or '<span class="pill approved" title="">Regeln: passt</span>'


def ai_box(job, sha):
    """Bericht des Workers auf der Prüfseite ("" ohne eingerichteten Worker und Bericht)."""
    r = AI_REPORTS.get(job, sha)
    if not r and not CFG.worker_key:
        return ""
    if not r:
        return '<div class="box"><h3>Bildprüfung (KI)</h3><p class="muted" style="margin:0">Noch nicht angesehen.</p></div>'
    found = r["findings"]
    pill = verdict_pill(found) if found else '<span class="pill approved">nichts gefunden</span>'
    return (f'<div class="box"><h3>Bildprüfung (KI)</h3><p style="margin:0 0 8px">{pill} '
            f'<span class="muted small">{ago(r["at"])}</span></p>{findings_list(found)}'
            '<p class="muted small" style="margin:8px 0 0">Lokale KI, kann sich irren und etwas übersehen.</p></div>')


def findings_list(found):
    return '<ul class="finds">' + "".join(
        f'<li class="{f["level"]}"><b>{"Problem" if f["level"] == ruleslib.PROBLEM else "Warnung"}</b> {esc(f["text"])}</li>'
        for f in found) + "</ul>"


def dup_chips(dups):
    return "".join(f'<span class="chip dup" title="{esc(t)}">⧉ Duplikat</span>' for t, _ in dups[:1])


def news_chips(news):
    return "".join(f'<span class="chip new" title="Gibt es noch bei keinem veröffentlichten Theme">'
                   f'★ {esc(a)}: {esc(t)}</span>' for a, t in news)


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
            elif k == "language":
                x = ruleslib.LANG_NAMES.get(ruleslib.language_key(x), x)
            row = acc.setdefault(k, {}).setdefault(fold(x), [x, 0, 0])
            row[1] += 1
            row[2] += likes
    for c in COLOR_DE.values():
        for k in ("color", "accent"):
            acc.setdefault(k, {}).setdefault(fold(c), [c, 0, 0])
    for name in ruleslib.LANG_NAMES.values():
        acc.setdefault("language", {}).setdefault(fold(name), [name, 0, 0])
    out = {k: list(v.values()) for k, v in acc.items()}
    out["_rel"] = answer_parents(entries)
    return out


def answer_parents(entries):
    """Zu welchen übergeordneten Antworten eine Antwort gehört: {"character": {"kirby":
    ["game:kirbyplanetrobobot"]}}. So schlägt die Prüfseite (wie die App) zu einem Spiel oder
    Anime nur dessen Figuren vor."""
    firsts = {q[0] for q in QUESTIONS.values() if q}
    rel = {}
    for e in entries:
        d = {k: v for k, v in (e.get("details") or {}).items() if isinstance(v, str)}
        parents = [f"{p}:{fold(x)}" for p in firsts if p in d for x in detail_values(d[p])]
        if not parents:
            continue
        for k, v in d.items():
            if k in firsts or k in COMMON_KEYS:
                continue
            for x in detail_values(v):
                s = rel.setdefault(k, {}).setdefault(fold(x), [])
                s += [p for p in parents if p not in s]
    return rel


def canonical_details(details, known):
    """Gleiche Antwort anders geschrieben („genshin impact“, „Genshin-Impact“): die Schreibweise
    des schon veröffentlichten Themes nehmen, damit der Filter in „Entdecken“ nicht zerfällt."""
    out = {}
    for k, v in details.items():
        out[k] = ", ".join(known.get(k, {}).get(fold(x), x) for x in detail_values(v))
    return out


# ---------------------------------------------------------------------------------- Begriffe

_TERMS = {"t": 0.0, "v": None}
TERMS_LOCK = threading.Lock()


def terms_groups(max_age=60):
    """Begriffsgruppen aus terms.json im Repository (über die API, nicht den Cache von raw.)."""
    if _TERMS["v"] is not None and time.time() - _TERMS["t"] < max_age:
        return _TERMS["v"]
    groups = []
    try:
        _, data = http_json("GET", f"{CFG.github_api}/repos/{CFG.repo}/contents/terms.json?ref={CFG.branch}",
                            token=CFG.bot_token or None, timeout=20)
        parsed = json.loads(base64.b64decode(data.get("content", "")).decode("utf-8"))
        groups = parsed.get("groups", []) if parsed.get("format") == 1 else []
    except GitHubError as e:
        if e.status != 404:
            log("terms.json nicht lesbar:", e)
            if _TERMS["v"] is not None:
                return _TERMS["v"]
    except (OSError, ValueError, AttributeError) as e:
        log("terms.json nicht lesbar:", e)
    _TERMS.update(t=time.time(), v=termslib.clean(groups)[0])
    return _TERMS["v"]


def save_terms(groups, msg):
    """Gruppen prüfen und als terms.json committen. Gibt die Probleme (leer: gespeichert)."""
    groups, problems = termslib.clean(groups)
    if problems:
        return problems
    commit_files([("terms.json", termslib.dump(groups))], msg)
    _TERMS.update(t=time.time(), v=groups)
    return []


def group_title(g):
    n = g.get("names", {})
    return n.get("de") or n.get("en") or next(iter(n.values()), "") or (g.get("aliases") or [g["id"]])[0]


def unassigned_answers(entries, groups):
    """Antworten und Stichwörter veröffentlichter Themes ohne Begriffsgruppe:
    [(Text, Anzahl Themes, Fragen)], häufigste zuerst. Bekannte Farben fehlen (die kennt die App)."""
    owned = {termslib.fold(w) for g in groups for w in list(g["names"].values()) + g["aliases"]}
    known_colors = {termslib.fold(c) for c in list(COLOR_DE.values()) + list(COLORS)}
    acc = {}
    for e in entries:
        vals = [(k, x) for k, v in (e.get("details") or {}).items() if isinstance(v, str) for x in detail_values(v)]
        vals += [("tags", t) for t in e.get("tags", []) if isinstance(t, str)]
        for k, x in vals:
            f = termslib.fold(x)
            if not f or f in owned or k == "language" or (k in ("color", "accent") and f in known_colors):
                continue
            row = acc.setdefault(f, [x, set(), set()])
            row[1].add(e.get("id", ""))
            row[2].add(k)
    out = [(x, len(ids), keys) for x, ids, keys in acc.values()]
    out.sort(key=lambda r: (-r[1], r[0].lower()))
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
        # „category“ (erste) für ältere App-Versionen, „categories“ für alle.
        **({"category": cats_of(sub)[0], "categories": cats_of(sub)} if cats_of(sub) else {}),
        **({"details": sub["details"]} if sub.get("details") else {}),
        "file": f"themes/{tid}.detheme",
        "preview": f"previews/{tid}.png",
        **({"anim": f"previews/{tid}.gif"} if anim else {}),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "license": sub["license"],
        **({"ported_from": sub["ported_from"], "original_author": sub.get("original_author", "")}
           if sub.get("ported_from") else {}),
        **({"fork_of": sub["fork_of"]} if sub.get("fork_of") else {}),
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
        if content is None:  # Datei löschen
            blobs.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
            continue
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


def discord(url, title, text="", fields=(), image="", link="", color=0x5865F2):
    """Nachricht an einen Discord-Webhook, im Hintergrund. Erwähnt niemanden (@everyone, Rollen)."""
    if not url:
        return
    embed = {"title": title[:256], "color": color, "timestamp": now_iso()}
    if text:
        embed["description"] = text[:1500]
    if link:
        embed["url"] = link
    if fields:
        embed["fields"] = [{"name": n[:256], "value": (v or "–")[:1024], "inline": i} for n, v, i in fields][:10]
    if image:
        embed["image"] = {"url": image}
    body = {"username": "Display Engine", "embeds": [embed], "allowed_mentions": {"parse": []}}

    def run():
        for attempt in range(3):
            try:
                http_json("POST", url, body=body, timeout=20)
                return
            except GitHubError as e:
                wait = e.body.get("retry_after", 2) if isinstance(e.body, dict) else 2
                if e.status == 429 and attempt < 2:
                    time.sleep(min(float(wait), 30))
                    continue
                log("Discord-Nachricht ging nicht:", e.status)
                return
            except (OSError, ValueError) as e:
                log("Discord nicht erreichbar:", type(e).__name__)
                return

    threading.Thread(target=run, daemon=True).start()


def meta_link(tid):
    return f"{CFG.github_web}/{CFG.repo}/blob/{CFG.branch}/meta/{urllib.parse.quote(tid)}.json"


def theme_post(sub, tid, updated=False):
    """Neues oder geändertes Theme im Theme-Kanal."""
    fields = [("Von", sub.get("author") or sub.get("login", ""), True),
              ("Kategorie", cats_text(sub), True)]
    if sub.get("width"):
        fields.append(("Größe", f'{sub["width"]}×{sub["height"]}', True))
    if sub.get("tags"):
        fields.append(("Stichwörter", ", ".join(sub["tags"][:12]), False))
    discord(CFG.discord_themes, ("Theme geändert: " if updated else "Neues Theme: ") + sub["title"],
            sub.get("description", ""), fields, raw_url(f"previews/{tid}.png"), meta_link(tid),
            0xF0B232 if updated else 0x23A55A)


def remove_theme(tid, by, reason):
    """Ein veröffentlichtes Theme aus dem Repository nehmen (Datei, Vorschau, Animation, meta/).
    Den Katalog baut danach der Workflow „index“ neu."""
    if not CFG.bot_token:
        raise GitHubError(0, "GITHUB_BOT_TOKEN fehlt")
    if not THEME_ID.match(tid or ""):
        raise ValueError("ungültige Kennung")
    api = f"{CFG.github_api}/repos/{CFG.repo}"
    _, cur = http_json("GET", f"{api}/contents/meta/{tid}.json?ref={CFG.branch}", token=CFG.bot_token)
    entry = json.loads(base64.b64decode(cur["content"]).decode("utf-8"))
    paths = [f"meta/{tid}.json"]
    for k in ("file", "preview", "anim"):
        p = entry.get(k)
        if isinstance(p, str) and re.match(r"^(themes|previews)/[A-Za-z0-9_.-]+$", p) and ".." not in p:
            paths.append(p)
    commit_files([(p, None) for p in paths], f"Theme {tid} entfernt (von {by}): {reason[:120]}")
    return entry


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
    theme_post(sub, tid)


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
    cats = cats_of(sub)
    for k, v in (("category", cats[0] if cats else ""), ("categories", cats), ("details", details)):
        if v:
            entry[k] = v
        else:
            entry.pop(k, None)
    commit_files([(f"meta/{tid}.json", (json.dumps(entry, indent=2, ensure_ascii=False) + "\n").encode())],
                 f"Angaben von {tid} geändert (von {by})")


# --------------------------------------------------------------------------------- Dashboard

CSS = """
:root{--bg:#090c17;--panel:#141a2e;--card2:#1c2339;--input:#10152a;--header:#141a2e;--line:#eef3fb26;
--hover:#eef3fb14;--btn:#1c2339;--btn-h:#252d45;
--text:#eef3fb;--text2:#d3dae8;--muted:#cdd5e6;--dim:#aab3c9;--acc:#eef3fb;--acc-h:#ffffff;--acc2:#eef3fb;
--on-acc:#141a2e;--ok:#4ade80;--bad:#f87171;--warn:#fbbf24;--black:#0b0f1d}
*{box-sizing:border-box}html{color-scheme:dark}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 "Segoe UI",system-ui,-apple-system,sans-serif}
a{color:var(--acc2);text-decoration:none}a:hover{text-decoration:underline}
code{font:12px Consolas,ui-monospace,monospace;background:var(--input);padding:1px 5px;border-radius:10px;word-break:break-all}
.top{position:sticky;top:0;z-index:5;background:var(--panel);border-bottom:1px solid var(--line);height:64px;
display:flex;align-items:center;gap:22px;padding:0 18px}
.brand{display:flex;align-items:center;gap:10px;color:var(--text);font-weight:650;font-size:15px}
.brand:hover{text-decoration:none}.brand img{width:34px;height:34px;object-fit:contain}.brand span{color:var(--dim);font-weight:400}
.nav{display:flex;gap:2px}.nav a{color:var(--text2);padding:8px 16px;border-radius:20px;font-weight:500;font-size:15px}
.nav a:hover{background:var(--hover);color:var(--text);text-decoration:none}.nav a.on{background:var(--acc);color:var(--on-acc)}
.user{margin-left:auto;display:flex;align-items:center;gap:10px}
.avatar{width:30px;height:30px;border-radius:50%;background:var(--acc);color:var(--on-acc);display:grid;place-items:center;
font-weight:700;font-size:13px;text-transform:uppercase}
main{max-width:1400px;margin:0 auto;padding:16px 16px 60px}
h1{font-size:22px;margin:0;font-weight:650}
h2{font-size:12px;color:var(--dim);letter-spacing:.04em;text-transform:uppercase;margin:26px 0 10px;font-weight:700;
display:flex;align-items:center;gap:8px}
.count{background:var(--card2);color:var(--text2);border-radius:10px;padding:0 8px;font-size:11px;letter-spacing:0}
.muted{color:var(--dim)}.small{font-size:12px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px}
.stat{background:var(--panel);border-radius:16px;padding:12px 16px}
.stat b{display:block;font-size:26px;line-height:1.1;font-weight:650;color:var(--acc2)}.stat span{color:var(--dim);font-size:12px}
.stat.ok b{color:var(--ok)}.stat.bad b{color:var(--bad)}.stat.warn b{color:var(--warn)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px}
.card{background:var(--panel);border-radius:16px;overflow:hidden;color:inherit;display:block;outline:2px solid transparent;
outline-offset:-2px;transition:outline-color .1s}
a.card:hover{text-decoration:none;outline-color:#ffffff70}
a.card.album{box-shadow:6px 6px 0 var(--line)}
.albumbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 12px}
.albumbar input[type=text]{flex:1;min-width:180px}
.pick{display:flex;gap:6px;align-items:center;margin:0 0 4px;font-size:13px}
.thumb{position:relative;aspect-ratio:4/3;background:var(--black);overflow:hidden;margin:7px 7px 0;border-radius:14px}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.thumb .name{position:absolute;left:0;right:0;bottom:0;padding:28px 10px 8px;text-align:center;
background:linear-gradient(180deg,#0000,#000000d0)}
.ctitle{font-weight:600;font-size:14px;color:#fff;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.thumb .by{color:#ffffffb0;font-size:11.5px}
.cbody{padding:8px 10px 10px}
.chips{display:flex;flex-wrap:wrap;gap:4px}
.chip{background:transparent;border:1px solid var(--line);color:var(--text2);border-radius:11px;padding:0 8px;font-size:11.5px}
.chip.new{background:var(--warn);border-color:var(--warn);color:#111;font-weight:600}
.chip.dup{background:var(--bad);border-color:var(--bad);color:#fff;font-weight:600}
.callout.dup{border-color:var(--bad)}
.callout.new{border-color:var(--warn)}
.pill{display:inline-block;border-radius:11px;padding:1px 9px;font-size:12px;font-weight:600;color:#fff;background:#4e5058;
vertical-align:middle}
.pill.warn{background:var(--warn);color:#111}
.finds{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px}
.finds li{border-left:3px solid var(--warn);padding:1px 0 1px 9px;overflow-wrap:anywhere}.finds li.problem{border-color:var(--bad)}
.pill.pending{background:var(--acc)}.pill.approved{background:var(--ok)}.pill.rejected{background:var(--bad)}
.empty{background:var(--panel);border-radius:16px;padding:34px;text-align:center;color:var(--dim)}
.empty b{display:block;color:var(--text);font-size:16px;margin-bottom:4px}
.empty i{display:inline-grid;place-items:center;width:44px;height:44px;border-radius:50%;background:#4ade8026;color:var(--ok);
font-style:normal;font-size:22px;margin-bottom:10px}
table.list{width:100%;border-collapse:collapse;background:var(--panel);border-radius:16px;overflow:hidden}
.list th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--dim);font-weight:600;
padding:9px 12px;background:#00000018}
.list td{padding:9px 12px;border-top:1px solid var(--line);vertical-align:top}.list tr:hover td{background:var(--hover)}
.back{display:inline-block;margin-bottom:14px;color:var(--muted)}
.titlebar{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:18px}
.layout{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:12px;align-items:start}
.side{position:sticky;top:70px;display:flex;flex-direction:column;gap:8px}
.box{background:var(--panel);border-radius:16px;padding:14px 16px}
.box h3{margin:0 0 10px;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--dim)}
dl{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;margin:0}dt{color:var(--dim)}dd{margin:0;min-width:0}
.hero{background:var(--black);border-radius:16px;overflow:hidden}
.hero img{width:100%;max-height:470px;object-fit:contain;display:block}
.hint{color:var(--dim);font-size:12px;margin:8px 2px 0}
.desc{white-space:pre-wrap;color:var(--text2);margin:0}
.callout{background:#fbbf241a;color:var(--warn);border-radius:16px;padding:10px 12px}
.assets{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px}
.assets figure{margin:0;background:var(--panel);border-radius:16px;overflow:hidden}
.assets img,.assets video{width:100%;height:180px;object-fit:contain;background:var(--black);display:block}
.assets audio{width:100%;margin:12px 0 0;display:block}
.font{height:180px;display:grid;place-items:center;background:var(--black);font-size:54px;color:var(--text2)}
figcaption{font-size:12px;color:var(--muted);padding:8px 10px;word-break:break-all}
.texts{list-style:none;margin:0;padding:0}.texts li{padding:6px 0;border-top:1px solid var(--line)}
.texts li:first-child{border-top:0}.texts code{margin-right:8px}
details summary{cursor:pointer;color:var(--muted);margin:22px 0 8px}
pre{background:var(--input);padding:12px;border-radius:16px;overflow:auto;max-height:440px;
font:12px/1.45 Consolas,ui-monospace,monospace}
form{margin:0}.stack{display:flex;flex-direction:column;gap:8px}
.check{display:flex;gap:8px;align-items:flex-start;color:var(--text2);font-size:13px;cursor:pointer}
.check input{margin-top:3px;accent-color:var(--ok)}
hr{border:0;border-top:1px solid var(--line);margin:14px 0}
button{border:0;border-radius:10px;padding:9px 16px;color:#fff;background:var(--btn);font:inherit;font-weight:500;cursor:pointer;
transition:background .09s}button:hover{background:var(--btn-h)}
button.ok{background:var(--acc)}button.ok:hover{background:var(--acc-h)}
button.bad{background:var(--bad)}button.bad:hover{background:#fca5a5}button.acc{background:var(--acc)}
button.ghost{background:var(--btn);color:var(--text);padding:6px 12px}
button.ghost:hover{background:var(--btn-h)}button.wide{width:100%}
.err{background:#f8717122;border-left:3px solid var(--bad);padding:10px 14px;border-radius:10px;margin:10px 0}
.tgrp{background:var(--panel);border-radius:16px;margin:6px 0;padding:0 14px}
.tgrp summary{cursor:pointer;padding:10px 0}.tgrp form{padding-bottom:12px}
.tgrp .dbtn{margin:8px 0 0;background:none;padding:0}
.tnames{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:4px 12px;margin-bottom:8px}
.tnames label{display:block;margin:4px 0 2px}
.tassign{display:flex;gap:6px;align-items:center}.tassign select{min-width:180px}
select,input[type=text],textarea{width:100%;background:var(--input);color:var(--text);border:1px solid transparent;
border-radius:10px;padding:8px 10px;font:inherit;resize:vertical}
select:focus,input[type=text]:focus,textarea:focus{outline:0;border-color:var(--acc)}
details.ban summary{margin:0;color:var(--bad);font-size:13px}
.hello{min-height:calc(100vh - 56px);display:grid;place-items:center;padding:24px}
.hello .box{max-width:460px;text-align:center;padding:34px 30px}
.hello img{width:96px;height:96px;object-fit:contain}.hello h1{margin:12px 0 6px}.hello p{color:var(--text2)}
.btn{display:inline-block;background:var(--acc);color:var(--on-acc);border-radius:10px;padding:10px 18px;font-weight:600;margin-top:8px}
.btn:hover{background:var(--acc-h);text-decoration:none}
.toolbar{display:flex;gap:8px;align-items:center;margin-bottom:8px;flex-wrap:wrap}
.toolbar input{flex:1;min-width:220px}.toolbar select{width:auto;min-width:160px}
.list th[data-sort]{cursor:pointer;user-select:none}.list th[data-sort]:hover{color:var(--text)}
.list th.asc:after{content:" ▲"}.list th.desc:after{content:" ▼"}
.list td.t a{color:var(--text);font-weight:600}.list td .id{display:block;color:var(--dim);font-size:11.5px}
.tagbox{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.tag{display:inline-flex;align-items:center;gap:2px;background:var(--acc);color:var(--on-acc);border-radius:14px;
padding:3px 4px 3px 11px;font-size:13px;font-weight:500}
.tag button{background:transparent;color:var(--on-acc);padding:0 6px;border-radius:10px;font-size:15px;line-height:18px;opacity:.85}
.tag button:hover{background:#141a2e1f;opacity:1}
button.addpill{background:var(--card2);color:var(--text2);border-radius:14px;padding:4px 12px;font-size:13px}
button.addpill:hover{background:var(--btn-h);color:#fff}
.tsearch{position:relative}.tsearch input[type=text]{border-radius:17px;padding:7px 34px 7px 14px}
.tsearch .x{position:absolute;right:3px;top:3px;background:transparent;color:var(--muted);padding:3px 9px;border-radius:14px}
.tsearch .x:hover{background:var(--hover);color:var(--text)}
.tlist{list-style:none;margin:4px 0 0;padding:4px 0;background:var(--input);border-radius:16px;max-height:252px;overflow:auto;
box-shadow:0 8px 20px #0006}
.tlist li{padding:6px 12px;cursor:pointer}.tlist li b{display:block;font-weight:600;font-size:13px;color:var(--text)}
.tlist li span{font-size:11.5px;color:var(--dim)}.tlist li.on,.tlist li:hover{background:#eef3fb1f}
.tlist li.new b{color:var(--acc2)}
.tagf{display:flex;flex-direction:column;gap:6px}.tagf[hidden]{display:none}
.ferr{color:var(--bad);font-size:12.5px;margin:0;background:#da373c1a;border-radius:10px;padding:8px 10px}
.ic{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;
vertical-align:-3px;margin-right:7px}
h2{font-size:14px;color:var(--text);text-transform:none;letter-spacing:0;font-weight:600;padding-bottom:6px;
border-bottom:1px solid var(--line)}
.box h3{font-size:13px;color:var(--text);text-transform:none;letter-spacing:0;font-weight:600;padding-bottom:6px;
border-bottom:1px solid var(--line)}
.pill{text-transform:uppercase;font-size:10.5px;font-weight:700;letter-spacing:.03em;border-radius:3px;padding:2px 7px}
.pill.publishing{background:var(--warn);color:#111}
.sbox{position:relative;flex:1;min-width:220px;display:block}.sbox input{padding-right:34px}
.sbox .ic{position:absolute;right:4px;top:10px;color:var(--dim)}
.list td.tm{width:76px;padding:6px 0 6px 10px;vertical-align:middle}.list td.t{vertical-align:middle;padding-left:14px}
.tmb{display:block;width:64px;height:40px;padding:0;border-radius:10px;overflow:hidden;background:var(--black);
outline:2px solid transparent;outline-offset:-2px}
.tmb:hover{background:var(--black);outline-color:var(--acc)}.tmb img{width:100%;height:100%;object-fit:cover;display:block}
.tmb.none{display:grid;place-items:center;color:var(--dim)}
.flash{display:flex;align-items:center;gap:10px;background:#fbbf241a;color:var(--warn);border-radius:16px;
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
.acts{display:flex;flex-direction:column;gap:8px}
dialog.dlg{border:1px solid var(--line);border-radius:10px;background:var(--panel);color:var(--text);padding:0;
width:min(480px,92vw);box-shadow:0 24px 70px #000000b0}
dialog.dlg::backdrop{background:#000000a8;backdrop-filter:blur(2px)}
dialog.dlg form{padding:18px 20px 0;display:flex;flex-direction:column;gap:10px}
dialog.dlg h3{margin:0;font-size:18px;font-weight:650}dialog.dlg p{margin:0}
.dbtn{display:flex;justify-content:flex-end;gap:8px;margin:8px -20px 0;padding:12px 20px;background:#0000002e;
border-radius:0 0 10px 10px}.dbtn .ghost{padding:9px 16px}
.dprev{background:var(--black);border-radius:16px;overflow:hidden}.dprev img{width:100%;max-height:220px;object-fit:contain;display:block}
.fills{display:flex;flex-wrap:wrap;gap:6px}
.fills button{background:var(--card2);color:var(--text2);border-radius:14px;padding:3px 11px;font-size:12.5px}
.fills button:hover{background:var(--btn-h);color:#fff}
.durs{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:6px}
.durs label{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:16px;background:var(--input);cursor:pointer;
border:1px solid var(--line)}
.durs label:has(input:checked){border-color:var(--acc);background:#eef3fb1f}
.durs input{accent-color:var(--acc);margin:0}
.chart{padding:12px 14px 8px}.wchart{width:100%;height:auto;display:block}
.wchart .gl{stroke:var(--line);stroke-width:1}.wchart .ax{fill:var(--dim);font-size:11px}
.wchart .hit{fill:transparent}.wchart .wk:hover .hit{fill:#ffffff0d}
.legend{display:flex;flex-wrap:wrap;gap:16px;align-items:center;font-size:12.5px;color:var(--text2);margin-bottom:6px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
.legend .muted{margin-left:auto}
.tview summary{cursor:pointer;color:var(--dim);font-size:12px;margin-top:4px}.tview table{margin-top:8px}
a.stat{color:inherit}a.stat:hover{text-decoration:none;background:var(--hover)}.stat.rep b{color:var(--bad)}
.nb{display:inline-block;background:var(--bad);color:#fff;border-radius:9px;padding:0 6px;font-size:11px;font-weight:700;
margin-left:4px;line-height:17px}
.list td.r{text-align:right}
.pill.removed{background:#4e5058}.pill.rep{background:var(--bad)}
.rcard{display:flex;gap:14px;background:var(--panel);border-radius:16px;padding:12px;margin-bottom:8px}
.tmb.big{width:180px;height:112px;flex:none}
.rmain{flex:1;min-width:0;display:flex;flex-direction:column;gap:8px}
.rhead{display:flex;flex-wrap:wrap;align-items:center;gap:8px}.rhead b{font-size:15px}.rhead .count{margin-left:auto}
.rlist{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px}
.rlist li{background:var(--input);border-radius:5px;padding:7px 10px}.rlist .desc{margin:4px 0 0}
.racts{display:flex;flex-wrap:wrap;align-items:center;gap:10px}.racts form{margin-left:auto}
.chat{display:flex;gap:12px;align-items:flex-start;margin:0 0 14px;max-width:760px}
.bubble{background:var(--panel);border:1px solid var(--line);border-radius:4px 16px 16px 16px;padding:12px 16px;flex:1}
.bubble p{margin:4px 0 10px}.answers{display:flex;flex-wrap:wrap;gap:8px;margin-top:6px}
.answers input{flex:1;min-width:160px}
@media (max-width:1200px){.top{gap:10px}.user .muted{display:none}.nav a{padding-left:8px;padding-right:8px}}
@media (max-width:900px){.layout{grid-template-columns:1fr}.side{position:static}.nav{display:none}
.rcard{flex-direction:column}.tmb.big{width:100%;height:auto;aspect-ratio:16/10}}
/* Brise: helle Flächen tragen dunkle Schrift */
.pill.pending,.pill.approved,.pill.rejected,button.ok,button.bad,button.acc{color:var(--on-acc)}
.nav a,.brand{white-space:nowrap}.brand span{display:none}
.btn,.nav a.on,button.ok,.tag{font-weight:600}
button.ok:hover,button.acc:hover{background:var(--acc-h)}
.rbar{position:sticky;top:64px;z-index:4;display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:var(--panel);
border:1px solid var(--line);border-radius:16px;padding:8px 10px 8px 16px;margin:0 0 14px}
.rbar b{font-size:14px}.rbar .pos{color:var(--dim)}.rbar .sp{margin-left:auto}
.rbar a{display:inline-block;padding:7px 14px;border-radius:20px;background:var(--btn);color:var(--text);font-weight:500}
.rbar a:hover{background:var(--btn-h);text-decoration:none}.rbar a.off{opacity:.35;pointer-events:none}
.side{top:132px}@media (max-width:900px){.side{position:static}.rbar{top:0}}
"""


ADMIN_JS = r"""
// „Angaben bearbeiten“ speichert von selbst. Beim Freigeben gehen die Felder zusätzlich mit.
function autoSave() {
  const form = document.querySelector("form.edit");
  if (!form) return;
  const note = document.createElement("p");
  note.className = "muted small";
  note.textContent = "Änderungen werden automatisch gespeichert.";
  form.append(note);
  form.querySelector("button.save")?.remove();
  const state = () => new URLSearchParams(new FormData(form)).toString();
  // Veröffentlichte Themes: jedes Speichern ist ein Commit, deshalb länger warten.
  const wait = form.action.includes("/admin/theme/") ? 4000 : 800;
  let saved = state(), seen = saved, since = Date.now(), busy = false;
  setInterval(async () => {
    const now = state();
    if (now !== seen) { seen = now; since = Date.now(); if (now !== saved) note.textContent = "…"; return; }
    if (busy || now === saved || Date.now() - since < wait) return;
    busy = true;
    try {
      const r = await fetch(form.action, { method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: now });
      if (!r.ok) throw new Error(r.status);
      saved = now;
      note.textContent = "Gespeichert ✓";
    } catch {
      note.textContent = "Speichern ging nicht, neuer Versuch …";
      since = Date.now();
    }
    busy = false;
  }, 300);
}

// Prüfmodus mit der Tastatur: Pfeile blättern, Esc beendet.
function reviewKeys() {
  if (!document.getElementById("rquit")) return;
  document.addEventListener("keydown", e => {
    if (e.ctrlKey || e.altKey || e.metaKey || e.defaultPrevented) return;
    if (document.querySelector("dialog[open], .lb") || e.target.closest("input, textarea, select, video, audio")) return;
    const id = { ArrowLeft: "rprev", ArrowRight: "rnext", Escape: "rquit" }[e.key];
    const a = id && document.getElementById(id);
    if (a && !a.classList.contains("off")) location.href = a.href;
  });
}

document.addEventListener("DOMContentLoaded", () => {
  editForm();
  reviewKeys();
  autoSave();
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
  const cat = form.querySelector("[data-cat]");
  const order = JSON.parse(cat.dataset.q || "{}");
  const sync = () => {
    const chosen = [...cat.querySelectorAll("input:checked")].map(i => i.name.slice(4));
    for (const f of form.querySelectorAll(".tagf[data-cats]")) {
      const cats = f.dataset.cats.split(" ");
      f.hidden = !(cats.includes("*") || chosen.some(c => cats.includes(c)));
    }
    // Fragen in der Reihenfolge der Kategorien (wie in der App), Farben danach
    const color = form.querySelector('.tagf[data-key="color"]');
    const seen = new Set();
    for (const c of chosen)
      for (const k of order[c] || [])
        if (!seen.has(k)) { seen.add(k); color.before(form.querySelector(`.tagf[data-key="${k}"]`)); }
  };
  cat.addEventListener("change", sync);
  sync();
  // Figur nur aus dem gewählten Spiel/Anime (wie in der App): erlaubte Antworten oder null = alle.
  const rel = data._rel || {};
  const limit = key => () => {
    const chosen = [...cat.querySelectorAll("input:checked")].map(i => i.name.slice(4));
    const want = [];
    for (const c of chosen) {
      const q = order[c] || [];
      if (q.length > 1 && q[0] !== key && q.includes(key)) {
        const inp = form.querySelector(`input[name="d_${q[0]}"]`);
        for (const v of (inp ? inp.value : "").split(",").map(x => fold(x)).filter(Boolean))
          want.push(`${q[0]}:${v}`);
      }
    }
    if (!want.length) return null;
    return answer => (rel[key]?.[fold(answer)] || []).some(p => want.includes(p));
  };
  const pickers = [...form.querySelectorAll(".tagf")]
    .map(f => tagPicker(f, data[f.dataset.key] || [], limit(f.dataset.key)));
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

function tagPicker(field, known, limit) {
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
    const only = limit ? limit() : null;
    const rest = known.filter(k => !chosen.has(fold(k[0])) && (!only || only(k[0])));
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

// Zweite Fenster: Knopf mit data-dlg öffnet den Dialog; Abbrechen, Esc und Klick daneben schließen.
document.addEventListener("DOMContentLoaded", () => {
  for (const b of document.querySelectorAll("[data-dlg]")) {
    const d = document.getElementById(b.dataset.dlg);
    if (!d) continue;
    b.addEventListener("click", () => { d.showModal(); d.querySelector("textarea")?.focus(); });
  }
  for (const d of document.querySelectorAll("dialog.dlg")) {
    d.addEventListener("click", e => { if (e.target === d) d.close(); });
    for (const c of d.querySelectorAll("[data-close]")) c.addEventListener("click", () => d.close());
    d.querySelector("form")?.addEventListener("submit", e => {
      // Freigeben, Ablehnen und Sperren speichern die Angaben gleich mit.
      const edit = document.querySelector("form.edit");
      if (edit && /\/(approve|reject|ban)$/.test(e.target.getAttribute("action"))) {
        for (const [k, v] of new FormData(edit)) {
          if (e.target.elements.namedItem(k)) continue;
          const i = document.createElement("input");
          i.type = "hidden"; i.name = k; i.value = v;
          e.target.append(i);
        }
      }
      const btn = e.target.querySelector("button:not([type=button])");
      if (btn) { btn.disabled = true; btn.textContent = "Einen Moment …"; }
    });
  }
  // Vorschläge füllen das Grund-Feld.
  for (const f of document.querySelectorAll("[data-fill]")) {
    f.addEventListener("click", () => {
      const t = f.closest("form").querySelector("textarea");
      t.value = f.dataset.fill;
      t.focus();
    });
  }
  // Formulare mit data-confirm fragen vorher in einem Dialog nach.
  for (const form of document.querySelectorAll("form[data-confirm]")) {
    form.addEventListener("submit", e => {
      if (form.dataset.ok) return;
      e.preventDefault();
      const d = document.createElement("dialog");
      d.className = "dlg";
      d.innerHTML = '<form method="dialog"><h3>Sicher?</h3><p></p><div class="dbtn">'
        + '<button value="no" class="ghost">Abbrechen</button><button value="yes" class="ok">Ja</button></div></form>';
      d.querySelector("p").textContent = form.dataset.confirm;
      document.body.append(d);
      d.addEventListener("close", () => {
        if (d.returnValue === "yes") { form.dataset.ok = "1"; form.requestSubmit(); }
        d.remove();
      });
      d.showModal();
    });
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
               '<option value="rejected">abgelehnt</option><option value="removed">entfernt</option></select>'
               f'<span class="muted small"><b id="n">{len(done)}</b> Einträge</span></div>')
    rows = ""
    for x in done:
        words = [x["title"], x["login"], x.get("theme_id", ""), cats_text(x, ""),
                 x.get("reason", ""), x.get("decided_by", ""), status_text(x["status"]), " ".join(x.get("tags", [])),
                 *(show_values(k, v) for k, v in x.get("details", {}).items())]
        when = x.get("decided_at") or x["created"]
        rows += (f'<tr data-status="{esc(x["status"])}" data-text="{esc(" ".join(words).lower())}"'
                 + (f' data-poll="{x["id"]}"' if x["status"] == "publishing" else "") + '>'
                 f'<td class="tm">{thumb_cell(x)}</td>'
                 f'<td class="t"><a href="/admin/s/{x["id"]}">{esc(x["title"])}</a>'
                 + (f'<span class="id">{esc(x["theme_id"])}</span>' if x.get("theme_id") else "") + '</td>'
                 f'<td>{esc(x["login"])}</td>'
                 f'<td class="muted">{esc(cats_text(x, "–"))}</td>'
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
         "search": "M10.5 4a6.5 6.5 0 1 0 .01 0M15.5 15.5L20 20", "flag": "M5 21V4M5 4h12l-2.5 4.5L17 13H5",
         "globe": "M12 3a9 9 0 1 0 .01 0M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"}


def report_badge():
    n = len(REPORTS.open()) if REPORTS else 0
    return f' <span class="nb">{n}</span>' if n else ""


def icon(name):
    """Strich-Symbol wie in der App (24×24)."""
    return (f'<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="{ICONS[name]}"/></svg>')


def oldest_pending(subs):
    """Wartende Einreichungen, die älteste zuerst."""
    return sorted((x for x in subs if x["status"] == "pending"), key=lambda x: x["created"])


def review_queue():
    """Reihenfolge im Prüfmodus: wie in der Übersicht, Alben bleiben beieinander."""
    return [x["id"] for g in albums(oldest_pending(STORE.all())) for x in g]


def review_bar(stops, i, what):
    """Leiste über der Prüfseite. `stops`: Adressen der Reihe nach, `i`: die aktuelle."""
    def link(j, key, text):
        ok = 0 <= j < len(stops)
        return f'<a id="{key}" href="{stops[j] if ok else "#"}"{"" if ok else " class=off"}>{text}</a>'
    return (f'<div class="rbar"><b>Prüfmodus</b><span class="pos">{what} {i + 1} von {len(stops)} · '
            f'älteste zuerst</span><span class="sp"></span>{link(i - 1, "rprev", "← Zurück")}'
            f'{link(i + 1, "rnext", "Überspringen →")}<a id="rquit" href="/admin">Beenden (Esc)</a></div>')


def publish_flash(q):
    """Hinweis auf eine Freigabe, die im Hintergrund läuft."""
    sid = (q.get("frei") or [""])[0]
    x = STORE.get(sid) if SUB_ID.match(sid) else None
    if not x:
        return ""
    return (f'<div class="flash" data-poll="{x["id"]}"><span class="spin"></span><span class="ft">„{esc(x["title"])}“ '
            'wird im Hintergrund veröffentlicht. Du kannst direkt weitermachen.</span></div>')


def suggest_badge():
    n = len(AI_REPORTS.suggestions()) + sum(map(len, AI_REPORTS.questions().values())) if AI_REPORTS else 0
    return f'<span class="nb">{n}</span>' if n else ""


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
                               ("done", "/admin?ansicht=entschieden", "Entschieden", "check"),
                               ("catalog", "/admin/katalog", "Katalog", "grid"),
                               ("suggest", "/admin/vorschlaege", "Vorschläge" + suggest_badge(), "check"),
                               ("reports", "/admin/meldungen", "Meldungen" + report_badge(), "flag"),
                               ("displays", "/admin/displays", "Displays", "grid"),
                               ("terms", "/admin/begriffe", "Begriffe", "globe"))) + "</nav>"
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
    names = COLOR_DE if k in ("color", "accent") else ruleslib.LANG_NAMES if k == "language" else {}
    return ", ".join(names.get(x, x) for x in vals)


def edit_box(sub, sid, c, action=""):
    """Formular „Angaben bearbeiten“ auf der Prüfseite. Alle Fragen stehen im Formular; die
    gewählte Kategorie blendet die passenden ein (admin.js). Antworten und Stichwörter wählt man
    wie in der App aus einer Liste (mit Anzahl Themes und Likes) oder legt sie neu an."""
    entries = published_entries()
    chosen = cats_of(sub)
    # Mehrere Kategorien: Kästchen zum Ankreuzen (keins = automatisch).
    opts = "".join(f'<label class="small"><input type="checkbox" name="cat_{k}" value="1"'
                   f'{" checked" if k in chosen else ""}> {esc(l)}</label> '
                   for k, l in CATEGORY_LABELS.items())
    details = sub.get("details", {})
    keys = []
    for q in QUESTIONS.values():
        keys += [k for k in q if k not in keys]
    fields = ""
    for k in keys + COMMON_KEYS:
        cats = " ".join(c for c, q in QUESTIONS.items() if k in q) if k not in COMMON_KEYS else "*"
        shown = k in COMMON_KEYS or any(c in cats.split() for c in chosen)
        fields += (f'<div class="tagf" data-key="{k}" data-max="{MAX_VALUES}" data-cats="{cats}"{"" if shown else " hidden"}>'
                   f'<label class="small muted">{esc(DETAIL_LABELS.get(k, k))}</label>'
                   f'<input type="text" class="tagval" name="d_{k}" maxlength="400" '
                   f'value="{esc(show_values(k, details.get(k, "")))}"></div>')
    data = json.dumps(answer_stats(entries), ensure_ascii=False).replace("</", "<\\/")
    return ('<div class="box"><h3>Angaben bearbeiten</h3>'
            f'<form class="stack edit" method="post" action="{action or f"/admin/s/{sid}/edit"}">{c}'
            f'<script type="application/json" id="answers">{data}</script>'
            '<label class="small muted">Titel</label>'
            f'<input type="text" name="title" maxlength="80" required value="{esc(sub["title"])}">'
            '<label class="small muted">Kategorien (mehrere möglich, keine = automatisch)</label>'
            f'<div class="cats" data-cat="1" data-q="{esc(json.dumps(QUESTIONS))}">{opts}</div>'
            + fields +
            '<div class="tagf" data-key="tags" data-max="12"><label class="small muted">Stichwörter</label>'
            f'<input type="text" class="tagval" name="tags" maxlength="400" value="{esc(", ".join(sub.get("tags", [])))}"></div>'
            '<label class="small muted">Beschreibung</label>'
            f'<textarea name="description" rows="3" maxlength="1000">{esc(sub.get("description", ""))}</textarea>'
            '<p class="ferr" hidden></p>'
            + ('<p class="muted small" style="margin:0">Das Theme ist schon veröffentlicht: Speichern ändert '
               'seinen Eintrag im Katalog (meta/), der Katalog wird danach automatisch neu gebaut.</p>'
               '<button class="ok wide save">Speichern und im Katalog ändern</button>' if sub["status"] == "approved"
               else '<button class="wide save">Speichern</button>') + '</form></div>')


REJECT_HINTS = ["Fremde Bilder oder Videos ohne Erlaubnis", "Vorschau passt nicht zum Theme",
                "Funktioniert nicht richtig", "Gibt es schon", "Anstößiger Inhalt"]


def decide_dialogs(sub, sid, c):
    """Die zweiten Fenster für Freigeben, Ablehnen (Grund Pflicht) und Sperren (Grund und Dauer)."""
    who = f'<b>{esc(sub["login"])}</b>'
    name = f'<b>„{esc(sub["title"])}“</b>'
    ok = (f'<dialog id="dlg-ok" class="dlg"><form method="post" action="/admin/s/{sid}/approve">{c}'
          '<h3>Theme freigeben?</h3>'
          f'<div class="dprev"><img src="/admin/s/{sid}/file?name=preview.png" alt=""></div>'
          f'<p>{name} von {who} wird veröffentlicht und erscheint danach für alle in „Entdecken“.</p>'
          '<p class="muted small">Vorschau, Dateien und Texte sollten vorher angesehen sein: nichts '
          'Anstößiges, keine fremden Inhalte ohne Erlaubnis.</p>'
          '<div class="dbtn"><button type="button" class="ghost" data-close>Abbrechen</button>'
          '<button class="ok">Freigeben</button></div></form></dialog>')
    hints = "".join(f'<button type="button" data-fill="{esc(h)}">{esc(h)}</button>' for h in REJECT_HINTS)
    no = (f'<dialog id="dlg-no" class="dlg"><form method="post" action="/admin/s/{sid}/reject">{c}'
          '<h3>Theme ablehnen</h3>'
          f'<p>{name} von {who} wird nicht veröffentlicht. Den Grund sieht der Einsender in Display Engine.</p>'
          f'<label class="small muted">Grund *</label><div class="fills">{hints}</div>'
          '<textarea name="reason" rows="3" required minlength="3" maxlength="300" '
          'placeholder="Warum wird das Theme abgelehnt?"></textarea>'
          '<div class="dbtn"><button type="button" class="ghost" data-close>Abbrechen</button>'
          '<button class="bad">Ablehnen</button></div></form></dialog>')
    durs = "".join(f'<label><input type="radio" name="dauer" value="{k}"{" checked" if k == "7d" else ""} required>'
                   f'<span>{esc(t)}</span></label>' for k, t, _ in BAN_TIMES)
    ban = (f'<dialog id="dlg-ban" class="dlg"><form method="post" action="/admin/s/{sid}/ban">{c}'
           f'<h3>{esc(sub["login"])} sperren</h3>'
           f'<p>Lehnt {name} und alle anderen wartenden Themes von {who} ab. Während der Sperre kann das '
           'Konto nichts einreichen, bewerten oder melden.</p>'
           f'<label class="small muted">Dauer</label><div class="durs">{durs}</div>'
           '<label class="small muted">Grund *</label>'
           '<textarea name="reason" rows="2" required minlength="3" maxlength="300" '
           'placeholder="Steht beim Theme und in der Sperrliste"></textarea>'
           '<div class="dbtn"><button type="button" class="ghost" data-close>Abbrechen</button>'
           '<button class="bad">Ablehnen und sperren</button></div></form></dialog>')
    return ok + no + ban


def apply_edit(sub, f):
    """Die Felder aus „Angaben bearbeiten“ in die Einreichung übernehmen."""
    title = album_name(clean(f.get("title", ""), 80))
    if title:
        sub["title"] = title
    sub["description"] = clean(f.get("description", ""), 1000, lines=True)
    sub["tags"] = [clean(t, 30) for t in re.split(r"[,;]", f.get("tags", "")) if t.strip()][:12]
    cats = clean_categories([k for k in CATEGORY_LABELS if f.get("cat_" + k)])
    sub["categories"] = cats
    sub["category"] = cats[0] if cats else ""
    keys = questions_of(cats) + COMMON_KEYS
    sub["details"] = clean_details(json.dumps({k: f.get("d_" + k, "") for k in keys}))


def week_chart(subs, weeks=12):
    """Einreichungen je Woche (nach Eingang), gestapelt nach Ergebnis. SVG ohne Skript; Zahlen
    stehen im Tooltip und in der Tabelle darunter. Farben: freigegeben, wartet, abgelehnt."""
    today = datetime.date.today()
    start = today - datetime.timedelta(days=today.weekday(), weeks=weeks - 1)
    rows = [[0, 0, 0] for _ in range(weeks)]
    for x in subs:
        try:
            d = datetime.datetime.fromisoformat(x["created"]).date()
        except (KeyError, TypeError, ValueError):
            continue
        i = (d - start).days // 7
        if 0 <= i < weeks:
            st = x["status"]
            rows[i][0 if st in ("approved", "removed") else 2 if st == "rejected" else 1] += 1
    top = max(max(sum(r) for r in rows), 1)
    step = next(s for s in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000) if top / s <= 4)
    top = -(-top // step) * step
    w, h, left, bottom, pad = 720, 190, 30, 22, 8
    plot_h = h - bottom - pad
    band = (w - left) / weeks
    bar = min(34, band * 0.62)
    series = (("approved", "freigegeben", "var(--ok)"), ("pending", "wartet", "var(--acc)"),
              ("rejected", "abgelehnt", "var(--bad)"))
    out = [f'<svg class="wchart" viewBox="0 0 {w} {h}" role="img" aria-label="Einreichungen pro Woche">']
    for v in range(0, top + 1, step):
        y = pad + plot_h - v / top * plot_h
        out.append(f'<line class="gl" x1="{left}" x2="{w}" y1="{y:.1f}" y2="{y:.1f}"/>'
                   f'<text class="ax" x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">{v}</text>')
    table = ""
    for i, r in enumerate(rows):
        d0 = start + datetime.timedelta(weeks=i)
        d1 = d0 + datetime.timedelta(days=6)
        kw = d0.isocalendar()[1]
        x = left + i * band + (band - bar) / 2
        tip = (f"KW {kw} ({d0:%d.%m.}–{d1:%d.%m.}): " + ", ".join(f"{n} {lab}" for n, (_, lab, _) in zip(r, series))
               + f" – {sum(r)} insgesamt")
        g = [f'<g class="wk"><title>{esc(tip)}</title>'
             f'<rect class="hit" x="{left + i * band:.1f}" y="{pad}" width="{band:.1f}" height="{plot_h}"/>']
        y = pad + plot_h
        live = [k for k, n in enumerate(r) if n]
        for k in live:
            hh = r[k] / top * plot_h
            seg_top = y - hh
            gap = 2 if k != live[-1] else 0
            if k == live[-1]:
                rr = min(4, hh, bar / 2)
                path = (f"M{x:.1f},{y:.1f}V{seg_top + rr:.1f}Q{x:.1f},{seg_top:.1f} {x + rr:.1f},{seg_top:.1f}"
                        f"H{x + bar - rr:.1f}Q{x + bar:.1f},{seg_top:.1f} {x + bar:.1f},{seg_top + rr:.1f}V{y:.1f}Z")
                g.append(f'<path d="{path}" fill="{series[k][2]}"/>')
            else:
                g.append(f'<rect x="{x:.1f}" y="{seg_top + gap:.1f}" width="{bar:.1f}" height="{max(hh - gap, 0.5):.1f}" '
                         f'fill="{series[k][2]}"/>')
            y = seg_top
        # Jede zweite Woche, von „diese Woche“ aus gezählt, damit nichts überlappt.
        if (weeks - 1 - i) % 2 == 0:
            last = i == weeks - 1
            g.append(f'<text class="ax" x="{x + (bar if last else bar / 2):.1f}" y="{h - 6}" '
                     f'text-anchor="{"end" if last else "middle"}">'
                     f'{"diese Woche" if i == weeks - 1 else f"KW {kw}"}</text>')
        out.append("".join(g) + "</g>")
        table += (f"<tr><td>KW {kw} <span class='muted small'>{d0:%d.%m.}–{d1:%d.%m.}</span></td>"
                  + "".join(f"<td>{n}</td>" for n in r) + f"<td><b>{sum(r)}</b></td></tr>")
    out.append("</svg>")
    legend = ('<div class="legend">' + "".join(f'<span><i style="background:{c}"></i>{lab}</span>' for _, lab, c in series)
              + f'<span class="muted small">{sum(map(sum, rows))} Einreichungen in {weeks} Wochen</span></div>')
    tab = ('<details class="tview"><summary>Als Tabelle</summary><table class="list"><tr><th>Woche</th>'
           + "".join(f"<th>{lab}</th>" for _, lab, _ in series) + "<th>Summe</th></tr>" + table + "</table></details>")
    return '<div class="box chart">' + legend + "".join(out) + tab + "</div>"


def fork_html(f):
    """„Fork von“ im Dashboard: Titel (mit Verweis, falls geteilt) und Urheber."""
    t = esc(f.get("title", "")) or "<span class='muted'>?</span>"
    if f.get("id"):
        t = f"<a href='{esc(meta_link(f['id']))}' rel='noreferrer' target='_blank'>{t}</a>"
    else:
        t += " <span class='muted'>(nicht in Entdecken)</span>"
    return t + (f" · {esc(f['author'])}" if f.get("author") else "")


def sub_card(s, news=(), dups=()):
    ai = AI_REPORTS.get("s-" + s["id"], s.get("sha256"))
    chips = [esc(s["license"]), size_text(s.get("size", 0))]
    if s.get("ported_from"):
        chips.insert(0, "Portiert")
    if s.get("fork_of"):
        chips.insert(0, "Fork")
    if s.get("width"):
        chips.append(f'{s["width"]}×{s["height"]}')
    chips += [esc(t) for t in s.get("tags", [])[:3]]
    return (f'<a class="card" href="/admin/s/{s["id"]}"><div class="thumb">'
            f'<img loading="lazy" src="/admin/s/{s["id"]}/file?name=preview.png" alt="">'
            f'<div class="name"><div class="ctitle">{esc(s["title"])}</div>'
            f'<div class="by">{esc(s["login"])} · {ago(s["created"])}</div></div></div>'
            '<div class="cbody"><div class="chips">' + verdict_pill(rule_findings(STORE.theme_path(s["id"]), s))
            + (verdict_pill(ai["findings"]).replace('">', '">KI: ') if ai and ai["findings"] else "") + dup_chips(dups) + news_chips(news)
            + "".join(f'<span class="chip">{c}</span>' for c in chips)
            + '</div></div></a>')


SIZE_WORDS = {"vertical", "horizontal", "portrait", "landscape", "large", "small", "compact", "wide",
              "tall", "hochkant", "quer"}


def album_name(title):
    """Titel ohne Größenangaben am Ende: „Night Owl (800x480)“ → „Night Owl“."""
    words = str(title).split()
    while len(words) > 1:
        w = words[-1].lower().strip("()[]_-–·/|")
        if not (w == "" or w in SIZE_WORDS or re.fullmatch(r"\d+[x×]\d+", w)):
            break
        words.pop()
    return " ".join(words)


def albums(subs):
    """Einreichungen nach Album: gleicher Name vom selben Konto (und selben Urheber), wie in
    „Entdecken“. Reihenfolge der ersten Einreichung, größte Fassung zuerst."""
    out = {}
    for s in subs:
        key = (album_name(s["title"]).lower(), s["login"].lower(), s.get("original_author", "").strip().lower())
        out.setdefault(key, []).append(s)
    return [sorted(g, key=lambda s: (-s.get("width", 0) * s.get("height", 0), -s.get("width", 0)))
            for g in out.values()]


def album_count(group):
    sizes = {(s.get("width"), s.get("height")) for s in group}
    return f"{len(sizes)} Größen" if len(sizes) > 1 else f"{len(group)} Versionen"


def album_card(group):
    """Eine Karte für alle Fassungen; führt zur Albumseite."""
    s = group[0]
    found = [f for x in group for f in (rule_findings(STORE.theme_path(x["id"]), x) or [])]
    sizes = "".join(f'<span class="chip">{x["width"]}×{x["height"]}</span>' for x in group if x.get("width"))
    return (f'<a class="card album" href="/admin/album/{s["id"]}"><div class="thumb">'
            f'<img loading="lazy" src="/admin/s/{s["id"]}/file?name=preview.png" alt="">'
            f'<div class="name"><div class="ctitle">{esc(album_name(s["title"]))}</div>'
            f'<div class="by">{esc(s["login"])} · {ago(s["created"])}</div></div></div>'
            f'<div class="cbody"><div class="chips"><span class="pill pending">{album_count(group)}</span>'
            + verdict_pill(list({f["text"]: f for f in found}.values())) + sizes + "</div></div></a>")


def drop_false_origin(store):
    """Einmalige Korrektur: Ein Upload-Skript hat eigene Themes als „Fan art“ von „Unknown“
    gemeldet. Sie sind nicht umgewandelt."""
    for x in store.all():
        if x["status"] == "pending" and x.get("ported_from") == "Fan art, own theme layout" \
                and x.get("original_author") == "Unknown":
            x.update(ported_from="", original_author="")
            store.save(x)


def drop_size_suffixes(store):
    """Wartende Einreichungen von Größenzusätzen im Namen befreien."""
    for x in store.all():
        title = x.get("title", "")
        # Anderes Motiv als das Album „Gabimaru – Flames“: eigener Name, sonst verschmelzen beide.
        new = "Gabimaru – Hell's Fire" if title == "Gabimaru – Flames (1920x462)" else album_name(title)
        if x["status"] == "pending" and new != title:
            x["title"] = new
            store.save(x)


def add_languages(store):
    """Wartende Einreichungen ohne Angabe zur Sprache bekommen sie aus ihren festen Texten."""
    for x in store.all():
        if x["status"] != "pending" or (x.get("details") or {}).get("language"):
            continue
        try:
            with zipfile.ZipFile(store.theme_path(x["id"])) as z:
                theme = json.loads(z.read("theme.json").decode("utf-8-sig"))
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            continue
        x["details"] = dict(x.get("details") or {}, language=ruleslib.static_language(theme))
        x["tags"] = [t for t in x.get("tags") or [] if fold(t) not in {fold(t) for t in ruleslib.LANG_TAGS}]
        store.save(x)


def ban_until(b):
    if not b.get("until"):
        return '<span class="pill rejected">dauerhaft</span>'
    try:
        left = datetime.datetime.fromisoformat(b["until"]) - datetime.datetime.now(datetime.timezone.utc)
    except ValueError:
        return esc(b["until"])
    secs = int(left.total_seconds())
    rest = f"noch {secs // 86400} Tg." if secs >= 86400 else f"noch {max(1, secs // 3600)} Std."
    return f'{esc(b["until"][:16].replace("T", " "))} <span class="muted small">({rest})</span>'


def status_text(st):
    return {"pending": "wartet", "approved": "freigegeben", "rejected": "abgelehnt",
            "publishing": "wird veröffentlicht …", "removed": "entfernt"}.get(st, st)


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
                # Der letzte Eintrag stammt vom eigenen Proxy; alles davor kann jeder selbst mitschicken.
                return fwd.split(",")[-1].strip()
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
        if CFG.public_url.startswith("https://"):
            self.send_header("Strict-Transport-Security", "max-age=31536000")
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

    def drain(self, limit):
        """Upload verwerfen, ohne ihn im Speicher zu halten: Wer mitten im Senden abgewiesen
        wird, sieht sonst keinen Grund."""
        try:
            n = min(int(self.headers.get("Content-Length", "")), limit)
        except ValueError:
            return
        while n > 0:
            chunk = self.rfile.read(min(1 << 16, n))
            if not chunk:
                return
            n -= len(chunk)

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
            # Wer aus ADMINS verschwindet, ist auch in laufenden Sitzungen draußen.
            if s and s["expires"] > time.time() and s["login"].lower() in CFG.admins:
                return s
        return None

    # ---------- Verteiler
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        # Wer im Panel angemeldet ist, lädt pro Seite viele Vorschaubilder: kein Mengen-Limit.
        if not self.session() and not self.path.startswith("/api/worker/") and not API_RATE.ok(self.client_ip()):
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
        if p == "/api/displays":
            return self.json(200, {"ask": DISPLAYS.ask(q.get("model", [""])[0])})
        if p == "/api/submissions":
            return self.api_mine()
        if p == "/api/votes":
            return self.api_votes()
        if p == "/admin/login":
            return self.admin_login()
        if p == "/admin/callback":
            return self.admin_callback(q)
        if p.startswith("/api/worker/"):
            return self.api_worker_get(p, q)
        if p.startswith("/admin"):
            s = self.session()
            if not s:
                return self.redirect("/admin/login")
            if p in ("/admin", "/admin/"):
                return self.admin_list(s, q)
            if p == "/admin/vorschlaege":
                return self.admin_suggestions(s)
            if p == "/admin/displays":
                return self.admin_displays(s)
            if p == "/admin/meldungen":
                return self.admin_reports(s)
            if p == "/admin/begriffe":
                return self.admin_terms(s, q)
            if p == "/admin/katalog":
                return self.admin_catalog(s)
            m = re.match(r"^/admin/theme/([A-Za-z0-9._-]{1,80})$", p)
            if m:
                return self.admin_theme(s, m.group(1), q)
            m = re.match(r"^/admin/album/([a-f0-9]{16})$", p)
            if m:
                return self.admin_album(s, m.group(1), q)
            m = re.match(r"^/admin/s/([a-f0-9]{16})(/file|/status)?$", p)
            if m and m.group(2) == "/status":
                x = STORE.get(m.group(1)) or {}
                return self.json(200, {"status": x.get("status", ""), "text": status_text(x.get("status", "")),
                                       "theme_id": x.get("theme_id", "")})
            if m and m.group(2):
                return self.admin_file(m.group(1), (q.get("name") or [""])[0])
            if m:
                return self.admin_detail(s, m.group(1), q)
        self.send(404, "Nicht gefunden")

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        p = u.path
        if p == "/api/submissions":
            return self.api_submit()
        if p == "/api/votes":
            return self.api_vote()
        if p == "/api/reports":
            return self.api_report()
        if p == "/api/displays":
            return self.api_display()
        if p == "/api/stats":
            return self.api_stats()
        if p == "/api/worker/report":
            return self.api_worker_report()
        if p.startswith("/admin/"):
            s = self.session()
            f = self.form()
            if not s or not secrets.compare_digest(f.get("csrf", "").encode(), s["csrf"].encode()):
                return self.send(403, "Sitzung abgelaufen – bitte neu anmelden.")
            if p == "/admin/logout":
                with SESS_LOCK:
                    SESSIONS.pop(s["sid"], None)
                return self.redirect("/", {"Set-Cookie": "de_admin=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax"})
            m = re.match(r"^/admin/album/([a-f0-9]{16})/(approve|reject)$", p)
            if m:
                return self.admin_album_action(s, m.group(1), m.group(2), f)
            m = re.match(r"^/admin/theme/([A-Za-z0-9._-]{1,80})/edit$", p)
            if m:
                return self.admin_theme_edit(s, m.group(1), f)
            m = re.match(r"^/admin/s/([a-f0-9]{16})/edit$", p)
            if m:
                return self.admin_edit(s, m.group(1), f)
            m = re.match(r"^/admin/s/([a-f0-9]{16})/(approve|reject|ban)$", p)
            if m:
                return self.admin_action(s, m.group(1), m.group(2), f)
            if p in ("/admin/meldungen/erledigt", "/admin/meldungen/entfernen"):
                return self.admin_report_action(s, p.rsplit("/", 1)[1], f)
            if p in ("/admin/begriffe/zuordnen", "/admin/begriffe/speichern", "/admin/begriffe/loeschen"):
                return self.admin_terms_action(s, p.rsplit("/", 1)[1], f)
            if p == "/admin/displays/verwerfen":
                DISPLAYS.drop(f.get("model", ""))
                log("Display-Antworten verworfen:", f.get("model", "")[:60], "von", s["login"])
                return self.redirect("/admin/displays")
            if p == "/admin/antwort":
                return self.admin_answer(s, f)
            if p == "/admin/vorschlag":
                return self.admin_suggestion_action(s, f)
            if p == "/admin/entsperren":
                b = STORE.unban(f.get("uid", ""))
                if b:
                    log("entsperrt:", b.get("login"), "von", s["login"])
                return self.redirect("/admin#sperren")
        self.send(404, "Nicht gefunden")

    # ---------- Prüf-Worker: Themes abholen, Berichte abgeben, sonst nichts
    def worker_ok(self):
        """Prüft den Schlüssel in gleichbleibender Zeit. Falsche Versuche sind je IP begrenzt."""
        if not CFG.worker_key:
            self.send(404, "Nicht gefunden")
            return False
        if secrets.compare_digest(self.bearer().encode(), CFG.worker_key.encode()):
            return True
        if WORKER_FAILS.ok(self.client_ip()):
            self.error(401, "auth")
        else:
            self.error(429, "rate")
        return False

    def api_worker_get(self, p, q):
        if not self.worker_ok():
            return
        if p == "/api/worker/list":
            return self.json(200, {"jobs": [{"job": j, "sha256": e.get("sha256", ""), "title": e.get("title", "")}
                                            for j, e in worker_jobs()]})
        if p == "/api/worker/next":
            skip = set((q.get("skip") or [""])[0].split(","))
            for job, entry in worker_jobs():
                if job in skip:
                    continue
                sha = entry.get("sha256", "")
                if sha and not AI_REPORTS.get(job, sha):
                    return self.json(200, {"job": job, "sha256": sha, "entry": {k: entry.get(k) for k in WORKER_FIELDS}})
            return self.json(200, {})
        if p == "/api/worker/theme":
            want = (q.get("job") or [""])[0]
            entry = next((e for job, e in worker_jobs() if job == want), None)
            data = job_data(want, entry) if entry else None
            if data:
                return self.send(200, data, "application/octet-stream")
        self.send(404, "Nicht gefunden")

    def api_worker_report(self):
        if not self.worker_ok():
            return
        try:
            body = json.loads(self.read_body(64 * 1024) or b"")
            job, sha, found = body["job"], body["sha256"], clean_findings(body["findings"])
        except (ValueError, KeyError, TypeError, RecursionError):
            return self.error(400, "bad_report")
        jobs = {j: e.get("sha256") for j, e in worker_jobs()}
        suggestions = clean_suggestions(body.get("suggestions"))
        version = body.get("v")
        if found is None or not isinstance(job, str) or not sha or jobs.get(job) != sha:
            return self.error(400, "bad_report")
        AI_REPORTS.put(job, sha, found, jobs, suggestions, version,
                       clean_questions(body.get("questions")))
        self.json(201, {"ok": True})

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
                 "status": {"publishing": "pending", "removed": "rejected"}.get(s["status"], s["status"]),
                 "reason": s.get("reason", ""),
                 "created": s["created"], "theme_id": s.get("theme_id", "")}
                for s in STORE.all() if s["user_id"] == user["id"]][:50]
        self.json(200, {"login": user["login"], "submissions": mine})

    def api_votes(self):
        """Zahlen für alle; mit gültiger Anmeldung dazu die eigenen Stimmen."""
        out = {"votes": VOTES.all(), "stats": STATS.all()}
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

    def api_stats(self):
        """{"theme": Kennung, "event": "download" | "fav" | "unfav", "client": 32 Hexzeichen}."""
        if not STATS_RATE.ok(self.client_ip()):
            return self.error(429, "rate")
        try:
            body = json.loads(self.read_body(2048) or b"")
            tid, event, client = body["theme"], body["event"], body["client"]
        except (ValueError, KeyError, TypeError):
            return self.error(400, "bad_report")
        if (not isinstance(tid, str) or not THEME_ID.match(tid) or event not in ("download", "fav", "unfav")
                or not isinstance(client, str) or not re.match(r"^[0-9a-f]{32}$", client)):
            return self.error(400, "bad_report")
        if not KNOWN.has(tid):
            return self.error(404, "unknown_theme")
        STATS.event(tid, event, client)
        d, fav = STATS.get(tid)
        self.json(200, {"theme": tid, "downloads": d, "favs": fav})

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

    def api_report(self):
        """{"theme": Kennung, "reason": Grund-Schlüssel, "text": Freitext}. Anmeldung freiwillig;
        je IP und Theme zählt eine offene Meldung."""
        if not REPORT_RATE.ok(self.client_ip()):
            return self.error(429, "rate")
        raw = self.read_body(8192)
        user = None
        if self.bearer():
            try:
                user = USERS.get(self.bearer())
            except GitHubDown:
                user = None
            if user and STORE.is_banned(user["id"]):
                return self.error(403, "report_banned")
        try:
            body = json.loads(raw or b"")
            tid, reason = body["theme"], body["reason"]
            text = clean(body.get("text", ""), 500, lines=True) if isinstance(body.get("text", ""), str) else ""
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.error(400, "bad_report")
        if not isinstance(tid, str) or not THEME_ID.match(tid) or not isinstance(reason, str) or reason not in REPORT_REASONS:
            return self.error(400, "bad_report")
        if reason == "other" and not text:
            return self.error(400, "report_text")
        if not KNOWN.has(tid):
            return self.error(404, "unknown_theme")
        who = hashlib.sha256(("de:" + self.client_ip()).encode()).hexdigest()[:16]
        open_ = REPORTS.open()
        if len(open_) >= 2000:
            return self.error(429, "report_full")
        if any(r["theme"] == tid and (r["ip_hash"] == who or (user and r.get("user_id") == user["id"])) for r in open_):
            return self.json(200, {"ok": True, "duplicate": True})
        REPORTS.add({"id": secrets.token_hex(8), "theme": tid, "reason": reason, "text": text, "at": now_iso(),
                     "login": user["login"] if user else "", "user_id": user["id"] if user else None,
                     "ip_hash": who, "status": "open"})
        log("Meldung:", tid, reason, user["login"] if user else "anonym")
        n = sum(r["theme"] == tid for r in open_) + 1
        title = next((x["title"] for x in STORE.all() if x.get("theme_id") == tid), tid)
        discord(CFG.discord_reports, f"Meldung: {title}", text,
                [("Grund", REPORT_REASONS[reason], True), ("Von", user["login"] if user else "anonym", True),
                 ("Offene Meldungen", str(n), True)],
                raw_url(f"previews/{tid}.png"), (CFG.public_url + "/admin/meldungen") if CFG.public_url else "",
                0xDA373C)
        self.json(201, {"ok": True})

    def api_display(self):
        """{"model": Kennung, "ok": bool, dazu DISPLAY_FIELDS}. Ohne Anmeldung."""
        if not REPORT_RATE.ok(self.client_ip()):
            return self.error(429, "rate")
        try:
            body = json.loads(self.read_body(4096) or b"")
            model, ok = body["model"], body["ok"]
            fields = {k: clean(str(body.get(k, "")), 80) for k in DISPLAY_FIELDS}
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.error(400, "bad_report")
        if not isinstance(model, str) or not MODEL_ID.match(model) or not isinstance(ok, bool):
            return self.error(400, "bad_report")
        who = address_key(self.client_ip())
        if not DISPLAYS.add({"model": model, "ok": ok, **fields, "at": now_iso(), "ip_hash": who}):
            return self.json(200, {"ok": True, "duplicate": True})
        log("Display:", model, "geht" if ok else "geht nicht")
        discord(CFG.discord_reports, f"Display {'geht' if ok else 'geht NICHT'}: {fields['vendor']} {fields['name']}",
                "", [("Modell", model, True), ("USB", fields["usb"] or "-", True), ("Version", fields["app"] or "-", True)],
                "", (CFG.public_url + "/admin/displays") if CFG.public_url else "",
                0x2DA44E if ok else 0xDA373C)
        self.json(201, {"ok": True})

    def admin_displays(self, s):
        by = {}
        for r in DISPLAYS.all():
            by.setdefault(r["model"], []).append(r)
        cards = ""
        for model, rs in sorted(by.items(), key=lambda kv: max(r["at"] for r in kv[1]), reverse=True):
            yes = sum(r["ok"] for r in rs)
            rows = "".join(
                f'<tr><td>{"geht" if r["ok"] else "<b>geht nicht</b>"}</td><td>{esc(r["usb"])}</td>'
                f'<td>{esc(r["firmware"] or "-")}</td><td>{esc(r["framebuffer"])}, {esc(r["rotation"])}°</td>'
                f'<td>{esc(r["app"])}, {esc(r["os"])}</td><td>{esc(ago(r["at"]))}</td></tr>'
                for r in reversed(rs))
            cards += (f'<div class="card"><h2>{esc(rs[-1]["vendor"])} {esc(rs[-1]["name"])}</h2>'
                      f'<p class="muted">{esc(model)} · {esc(rs[-1]["family"])} · {yes}× geht, {len(rs) - yes}× geht nicht</p>'
                      '<table><tr><th>Ergebnis</th><th>USB</th><th>Firmware</th><th>Bildspeicher</th>'
                      f'<th>Programm</th><th>Wann</th></tr>{rows}</table>'
                      '<form method="post" action="/admin/displays/verwerfen">'
                      f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
                      f'<input type="hidden" name="model" value="{esc(model)}">'
                      '<button class="ghost">Antworten verwerfen</button></form></div>')
        body = "<h1>Displays</h1>" + (cards or '<p class="muted">Noch keine Antworten.</p>')
        self.send(200, page("Displays", body, s, "displays"))

    def api_submit(self):
        if not (CFG.client_id and CFG.bot_token):
            return self.error(409, "off")
        if not SUBMIT_RATE.ok(self.client_ip()):
            return self.error(429, "rate")
        # Erst das Konto, dann der Upload: Ohne Anmeldung landet nichts im Speicher.
        try:
            user = USERS.get(self.bearer())
        except GitHubDown:
            self.drain(CFG.max_upload)
            return self.error(503, "github_down")
        if not user or STORE.is_banned(user["id"]):
            self.drain(CFG.max_upload)
            return self.error(403, "banned") if user else self.error(401, "auth")
        with UPLOADS:
            self.receive(user)

    def receive(self, user):
        """Der eigentliche Upload eines angemeldeten Kontos (höchstens zwei gleichzeitig)."""
        data = self.read_body(CFG.max_upload)
        if data is None:
            return self.error(413, "size", CFG.max_upload // (1024 * 1024))
        if user["login"].lower() not in CFG.admins and account_days(user) < CFG.min_account_days:
            return self.error(403, "young", CFG.min_account_days)
        subs = STORE.all()
        mine = [s for s in subs if s["user_id"] == user["id"]]
        # Wer ins Panel darf (ADMINS), prüft ohnehin selbst: keine Mengen-Limits.
        if user["login"].lower() not in CFG.admins:
            if sum(s["status"] == "pending" for s in mine) >= CFG.max_pending_user:
                return self.error(429, "pending", CFG.max_pending_user)
            day = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).isoformat()
            if sum(s["created"] > day for s in mine) >= CFG.max_per_day:
                return self.error(429, "daily", CFG.max_per_day)
            if sum(s["status"] == "pending" for s in subs) >= CFG.max_pending_total:
                return self.error(429, "full")

        h = lambda k: urllib.parse.unquote(self.headers.get(k, ""))  # noqa: E731
        # Alle Größen eines Albums heißen gleich; die Größe steht daneben, nicht im Namen.
        title = album_name(clean(h("X-DE-Title"), 80))
        desc = clean(h("X-DE-Description"), 1000, lines=True)
        tags = [clean(t, 30) for t in re.split(r"[,;]", h("X-DE-Tags")) if t.strip()][:12]
        details = clean_details(h("X-DE-Details"))
        # Kategorien wie in der App (store.rs, CATEGORIES); leer = App leitet sie aus den Tags ab.
        # Ältere Apps schicken nur eine („X-DE-Category“).
        categories = clean_categories(h("X-DE-Categories").split(",") or [])
        if not categories:
            categories = clean_categories([h("X-DE-Category")])
        category = categories[0] if categories else ""
        if categories:  # nur Antworten auf Fragen, die es in diesen Kategorien gibt
            allowed = questions_of(categories) + COMMON_KEYS
            details = {k: v for k, v in details.items() if k in allowed}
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
        if not details.get("language"):
            details["language"] = ruleslib.static_language(r.theme)
        canvas = r.theme.get("canvas") or {}
        # Umgewandelt? Die Angabe im Theme zählt, die App schickt sie zusätzlich mit.
        origin = clean(h("X-DE-Origin"), 100) or (clean(meta["origin"], 100) if isinstance(meta.get("origin"), str) else "")
        original = clean(h("X-DE-Original-Author"), 100)
        if origin and not original:
            return self.error(400, "original")
        fork = fork_of(meta, published_cached())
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
            "categories": categories,
            "details": details,
            "license": lic,
            "ported_from": origin,
            "original_author": original if origin else "",
            **({"fork_of": fork} if fork else {}),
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
        discord(CFG.discord_themes, f"Neue Einreichung: {title}", desc,
                [("Von", user["login"], True), ("Kategorie", cats_text(info), True),
                 ("Wartend", str(sum(x["status"] == "pending" for x in subs) + 1), True)],
                link=(f"{CFG.public_url}/admin/s/{info['id']}" if CFG.public_url else ""), color=0x5865F2)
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
        self.redirect(f"{CFG.github_web}/login/oauth/authorize?{q}", {
            "Set-Cookie": f"de_state={state}; Max-Age=600; Path=/admin; HttpOnly; Secure; SameSite=Lax"})

    def admin_callback(self, q):
        state, code = (q.get("state") or [""])[0], (q.get("code") or [""])[0]
        with SESS_LOCK:
            ok = OAUTH_STATES.pop(state, 0) > time.time()
        # Die Anmeldung muss in dem Browser enden, in dem sie begonnen hat.
        mine = re.search(r"(?:^|;\s*)de_state=([A-Za-z0-9_-]+)", self.headers.get("Cookie", ""))
        ok = ok and bool(mine) and secrets.compare_digest(mine.group(1).encode(), state.encode())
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
            for k in [k for k, v in SESSIONS.items() if v["expires"] < time.time()]:
                del SESSIONS[k]
            SESSIONS[sid] = {"sid": sid, "login": u["login"], "csrf": secrets.token_urlsafe(24),
                             "expires": time.time() + 12 * 3600}
        log("Dashboard: angemeldet", u["login"])
        self.redirect("/admin", {"Set-Cookie": f"de_admin={sid}; Max-Age=43200; Path=/; HttpOnly; Secure; SameSite=Lax"})

    def admin_list(self, s, q):
        subs = STORE.all()
        pending = oldest_pending(subs)
        done = [x for x in subs if x["status"] != "pending"]
        n_ok = sum(x["status"] == "approved" for x in done)
        n_bad = sum(x["status"] == "rejected" for x in done)
        bans = STORE.active_bans()
        view = (q.get("ansicht") or [""])[0]
        body = ('<div class="stats">'
                f'<div class="stat"><b>{len(pending)}</b><span>warten auf Prüfung</span></div>'
                f'<div class="stat ok"><b>{n_ok}</b><span>freigegeben</span></div>'
                f'<div class="stat bad"><b>{n_bad}</b><span>abgelehnt</span></div>'
                f'<div class="stat warn"><b>{len(bans)}</b><span>gesperrte Konten</span></div>'
                f'<a class="stat rep" href="/admin/meldungen"><b>{len(REPORTS.open())}</b><span>offene Meldungen</span></a></div>')
        if view != "entschieden":
            body += '<h2>Einreichungen pro Woche</h2>' + week_chart(subs)
        body += publish_flash(q)
        if view != "entschieden":
            groups = albums(pending)
            body += (f'<h2>Wartet auf Prüfung <span class="count">{len(pending)}</span>'
                     + (f' <span class="muted small">in {len(groups)} Gruppen</span>' if len(groups) < len(pending) else "")
                     + "</h2>")
            pub = published_cached() if pending else []
            body += ('<div class="grid">' + "".join(
                sub_card(g[0], news_of(g[0], pub), duplicates_of(g[0], subs)) if len(g) == 1 else album_card(g)
                for g in groups)
                     + "</div>") if pending else \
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
        if bans:
            c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
            body += (f'<h2 id="sperren">Gesperrte Konten <span class="count">{len(bans)}</span></h2>'
                     '<table class="list"><tr><th>Konto</th><th>Grund</th><th>Seit</th><th>Bis</th><th>Durch</th><th></th></tr>'
                     + "".join(
                         f'<tr><td>{esc(b["login"])}</td><td class="muted">{esc(b.get("reason", ""))}</td>'
                         f'<td class="muted">{esc(b["at"][:10])}</td>'
                         f'<td>{ban_until(b)}</td><td class="muted">{esc(b.get("by", ""))}</td>'
                         f'<td class="r"><form method="post" action="/admin/entsperren" '
                         f'data-confirm="{esc(b["login"])} entsperren? Das Konto kann danach wieder einreichen, bewerten und melden.">'
                         f'{c}<input type="hidden" name="uid" value="{esc(uid)}"><button class="ghost">Entsperren</button></form></td></tr>'
                         for uid, b in bans) + "</table>")
        self.html(200, page("Theme-Prüfung", body, s, "done" if view == "entschieden" else "list"))

    def album_of(self, sid):
        """Wartende Einreichungen aus dem Album von `sid` (leer: gibt es nicht mehr)."""
        pending = oldest_pending(STORE.all())
        return next((g for g in albums(pending) if any(x["id"] == sid for x in g)), [])

    def admin_album(self, s, sid, q):
        group = self.album_of(sid)
        if not group:
            return self.redirect("/admin")
        c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
        pub, subs = published_cached(), STORE.all()
        cards = "".join(
            f'<div><label class="pick"><input type="checkbox" form="album" name="s_{x["id"]}" value="1" checked> '
            f'{x.get("width", "?")}×{x.get("height", "?")}</label>'
            + sub_card(x, news_of(x, pub), duplicates_of(x, subs)) + "</div>" for x in group)
        error = '<div class="flash">Zum Ablehnen bitte einen Grund angeben.</div>' if q.get("fehler") else ""
        groups = albums(oldest_pending(STORE.all()))
        stops = [f"/admin/album/{g[0]['id']}" if len(g) > 1 else f"/admin/s/{g[0]['id']}" for g in groups]
        at = next(i for i, g in enumerate(groups) if any(x["id"] == sid for x in g))
        body = (review_bar(stops, at, "Gruppe") + publish_flash(q)
                + f'<h2>{esc(album_name(group[0]["title"]))} '
                f'<span class="count">{album_count(group)}</span></h2>{error}'
                f'<form id="album" class="albumbar" method="post" action="/admin/album/{sid}/approve">{c}'
                f'<button>Ausgewählte freigeben</button>'
                f'<input type="text" name="reason" maxlength="300" placeholder="Grund zum Ablehnen">'
                f'<button class="ghost" formaction="/admin/album/{sid}/reject">Ausgewählte ablehnen</button></form>'
                f'<div class="grid">{cards}</div>')
        self.html(200, page("Album prüfen", body, s, "list"))

    def admin_album_action(self, s, sid, action, f):
        group = self.album_of(sid)
        chosen = [x for x in group if f.get(f"s_{x['id']}")]
        queue = review_queue()
        reason = clean(f.get("reason", ""), 300)
        if action == "reject" and not reason:
            return self.redirect(f"/admin/album/{sid}?fehler=grund")
        for sub in chosen:
            sub.update(decided_by=s["login"], decided_at=now_iso())
            if action == "approve":
                sub["status"] = "publishing"
                STORE.save(sub)
            else:
                sub.update(status="rejected", reason=reason)
                STORE.save(sub)
                STORE.drop_file(sub["id"])
                log("abgelehnt:", sub["id"], sub["login"], "von", s["login"])
        if action == "approve" and chosen:
            # Nacheinander: gleichzeitige Commits ins Repository würden sich gegenseitig stören.
            threading.Thread(target=lambda: [publish_bg(x["id"], s["login"]) for x in chosen], daemon=True).start()
        # Weiter mit dem, was in der Reihenfolge nach diesem Album kommt.
        inside = {x["id"] for x in group}
        last = max((i for i, x in enumerate(queue) if x in inside), default=-1)
        flash = f"?frei={chosen[0]['id']}" if action == "approve" and chosen else ""
        self.redirect(self.review_next(queue[last + 1:], flash))

    def review_next(self, ids, flash=""):
        """Adresse der nächsten wartenden Einreichung aus `ids`, sonst die Übersicht."""
        for x in ids:
            if (STORE.get(x) or {}).get("status") == "pending":
                return f"/admin/s/{x}{flash}"
        return f"/admin{flash}"

    def suggestion_target(self, job, fresh=False):
        """(Theme in der Form einer Einreichung, Bildadresse, Seite) zu einem Auftrag oder None."""
        if job.startswith("s-"):
            sub = STORE.get(job[2:])
            if not sub or sub["status"] != "pending":
                return None
            return sub, f"/admin/s/{sub['id']}/file?name=preview.png", f"/admin/s/{sub['id']}"
        tid = job[2:]
        if fresh:
            sub = self.catalog_sub(tid)
        else:
            entry = next((e for e in published_cached() if e.get("id") == tid), None)
            sub = entry and dict(entry, theme_id=tid, status="approved")
        return (sub, raw_url(sub.get("preview", "")), f"/admin/theme/{tid}") if sub else None

    def admin_suggestions(self, s):
        c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
        cards = []
        for job, items in AI_REPORTS.suggestions().items():
            target = self.suggestion_target(job)
            if not target:
                continue
            sub, img, link = target
            rows = ""
            for i, x in enumerate(items):
                field = x["field"]
                old = current_value(sub, field)
                new = x["value"]
                if field == "category":
                    old, new = (", ".join(CATEGORY_LABELS.get(k, k) for k in v.split(", ") if k) for v in (old, new))
                elif field != "tags":
                    old, new = show_values(field, old), show_values(field, new)
                if old == new:
                    continue
                label = {"tags": "Stichwörter", "category": "Kategorie"}.get(field, DETAIL_LABELS.get(field, field))
                rows += (f'<label class="check"><input type="checkbox" name="s_{i}" value="1" checked><span>'
                         f'<b>{esc(label)}</b>: <span class="muted">{esc(old or "–")}</span> → {esc(new)}</span></label>')
            if not rows:
                continue
            cards.append(f'<form class="rcard" method="post" action="/admin/vorschlag">{c}'
                         f'<input type="hidden" name="job" value="{esc(job)}">'
                         f'<a class="tmb big" href="{link}"><img loading="lazy" src="{esc(img)}" alt=""></a>'
                         f'<div class="rmain"><div class="rhead"><b>{esc(sub.get("title", ""))}</b></div>{rows}'
                         '<div class="racts"><button class="ok" name="act" value="take">Übernehmen</button>'
                         '<button class="ghost" name="act" value="drop">Ignorieren</button></div></div></form>')
        chat = ""
        for job, asked in AI_REPORTS.questions().items():
            target = self.suggestion_target(job)
            if not target:
                continue
            sub, img, link = target
            for i, q in enumerate(asked):
                buttons = "".join(f'<button class="ghost" name="option" value="{esc(o)}">{esc(o)}</button>'
                                  for o in q["options"])
                label = {"tags": "Stichwörter", "category": "Kategorie"}.get(q["field"],
                                                                             DETAIL_LABELS.get(q["field"], q["field"]))
                chat += (f'<form class="chat" method="post" action="/admin/antwort">{c}'
                         f'<input type="hidden" name="job" value="{esc(job)}"><input type="hidden" name="i" value="{i}">'
                         f'<a class="tmb" href="{link}"><img loading="lazy" src="{esc(img)}" alt=""></a>'
                         f'<div class="bubble"><small class="muted">{esc(sub.get("title", ""))} · {esc(label)}</small>'
                         f'<p>{esc(q["text"])}</p><div class="answers">{buttons}</div>'
                         '<div class="answers"><input name="text" maxlength="60" placeholder="Eigene Antwort …">'
                         '<button class="ok">Senden</button>'
                         '<button class="ghost" name="skip" value="1">Egal</button></div></div></form>')
        if chat:
            chat = '<h2>Fragen des Workers</h2><p class="muted">Deine Antwort steht danach im Theme.</p>' + chat
        body = (chat + '<h2>Vorschläge des Workers</h2><p class="muted">Angehakte Änderungen werden übernommen. '
                'Ein Stichwort, das danach kein Theme mehr hat, verschwindet von selbst aus den Filtern.</p>'
                + ("".join(cards) or '<div class="empty"><i>✓</i><b>Nichts offen</b></div>'))
        self.html(200, page("Vorschläge", body, s, "suggest"))

    def admin_answer(self, s, f):
        """Antwort auf eine Rückfrage: Sie kommt in das gefragte Feld, die Frage verschwindet."""
        job, i = f.get("job", ""), int(f.get("i") or 0) if str(f.get("i", "0")).isdigit() else -1
        asked = AI_REPORTS.questions().get(job) or []
        if not 0 <= i < len(asked):
            return self.redirect("/admin/vorschlaege")
        field = asked[i]["field"]
        value = "" if f.get("skip") else clean(f.get("option") or f.get("text", ""), 60)
        target = value and self.suggestion_target(job, fresh=True)
        if target:
            sub = dict(target[0])
            old = current_value(sub, field)
            # Stichwörter kommen dazu, alles andere wird ersetzt.
            new = f"{old}, {value}" if field == "tags" and old else value
            if field == "category":
                new = next((k for k, v in CATEGORY_LABELS.items() if fold(value) in (fold(k), fold(v))), "")
            chosen = clean_suggestions([{"field": field, "value": new}])
            if not chosen:
                return self.redirect("/admin/vorschlaege")
            apply_suggestions(sub, chosen)
            if job.startswith("p-"):
                try:
                    update_meta(sub, s["login"])
                except (GitHubError, OSError, KeyError, ValueError) as e:
                    log("Antwort nicht gespeichert:", job, e)
                    return self.html(409, page("Fehler", f"<p>Ändern im Katalog ging nicht: {esc(e)}</p>"
                                                         "<p><a href='/admin/vorschlaege'>Zurück</a></p>", s))
            else:
                STORE.save(sub)
            log("Rückfrage beantwortet:", job, field, "von", s["login"])
        AI_REPORTS.drop_question(job, i)
        self.redirect("/admin/vorschlaege")

    def admin_suggestion_action(self, s, f):
        job = f.get("job", "")
        items = AI_REPORTS.suggestions().get(job)
        if items and f.get("act") == "take":
            chosen = [x for i, x in enumerate(items) if f.get(f"s_{i}")]
            target = self.suggestion_target(job, fresh=True)
            if target and chosen:
                sub = dict(target[0])
                apply_suggestions(sub, chosen)
                if job.startswith("p-"):
                    try:
                        update_meta(sub, s["login"])
                    except (GitHubError, OSError, KeyError, ValueError) as e:
                        log("Vorschlag nicht gespeichert:", job, e)
                        return self.html(409, page("Fehler", f"<p>Ändern im Katalog ging nicht: {esc(e)}</p>"
                                                             "<p><a href='/admin/vorschlaege'>Zurück</a></p>", s))
                else:
                    STORE.save(sub)
                log("Vorschlag übernommen:", job, "von", s["login"])
        AI_REPORTS.drop_suggestions(job)
        self.redirect("/admin/vorschlaege")

    def admin_reports(self, s):
        reps = REPORTS.all()
        open_ = [r for r in reps if r["status"] == "open"]
        entries = {e.get("id"): e for e in published_entries()}
        subs = {x["theme_id"]: x for x in STORE.all() if x.get("theme_id")}
        c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'

        def title(tid):
            return (entries.get(tid) or subs.get(tid) or {}).get("title", tid)

        groups = {}
        for r in open_:
            groups.setdefault(r["theme"], []).append(r)
        body = f'<h2>Offene Meldungen <span class="count">{len(open_)}</span></h2>'
        if not groups:
            body += '<div class="empty"><i>✓</i><b>Keine offenen Meldungen</b>Meldungen aus „Entdecken“ erscheinen hier.</div>'
        for tid, rs in sorted(groups.items(), key=lambda g: (-len(g[1]), g[1][-1]["at"])):
            e = entries.get(tid) or {}
            sub = subs.get(tid)
            png = raw_url(f"previews/{tid}.png")
            gif = raw_url(e["anim"]) if e.get("anim") else png
            by = e.get("author") or (sub or {}).get("login", "")
            items = "".join(
                f'<li><span class="pill rep">{esc(REPORT_REASONS.get(r["reason"], r["reason"]))}</span> '
                f'<span class="muted small">{esc(r.get("login") or "anonym")} · {ago(r["at"])}</span>'
                + (f'<p class="desc">{esc(r["text"])}</p>' if r.get("text") else "") + "</li>" for r in rs)
            name = f"„{esc(title(tid))}“"
            body += (f'<div class="rcard"><button type="button" class="tmb big" data-png="{esc(png)}" data-gif="{esc(gif)}" '
                     f'data-title="{esc(title(tid))}"><img loading="lazy" src="{esc(png)}" alt=""></button>'
                     f'<div class="rmain"><div class="rhead"><b>{esc(title(tid))}</b> <code>{esc(tid)}</code>'
                     f'<span class="muted small">von {esc(by or "?")}</span><span class="count">{len(rs)} '
                     f'{"Meldung" if len(rs) == 1 else "Meldungen"}</span></div><ul class="rlist">{items}</ul>'
                     f'<div class="racts"><a class="small" href="{esc(meta_link(tid))}" target="_blank" rel="noreferrer">Im Repository</a>'
                     + (f'<a class="small" href="/admin/s/{sub["id"]}">Einreichung</a>' if sub else "")
                     + f'<form method="post" action="/admin/meldungen/erledigt">{c}<input type="hidden" name="theme" value="{esc(tid)}">'
                     '<button class="ghost">Erledigt, Theme bleibt</button></form>'
                     f'<button type="button" class="bad" data-dlg="rm-{esc(tid)}">Theme entfernen …</button></div></div>'
                     f'<dialog id="rm-{esc(tid)}" class="dlg"><form method="post" action="/admin/meldungen/entfernen">{c}'
                     f'<input type="hidden" name="theme" value="{esc(tid)}"><h3>Theme entfernen?</h3>'
                     f'<p>{name} wird aus dem Repository gelöscht (Datei, Vorschau, Eintrag) und verschwindet nach dem '
                     'nächsten Katalog-Bau aus „Entdecken“. Wer es schon geladen hat, behält es.</p>'
                     '<label class="small muted">Grund *</label><textarea name="reason" rows="2" required minlength="3" '
                     f'maxlength="300">{esc(REPORT_REASONS.get(rs[0]["reason"], ""))}</textarea>'
                     '<div class="dbtn"><button type="button" class="ghost" data-close>Abbrechen</button>'
                     '<button class="bad">Entfernen</button></div></form></dialog></div>')
        done = [r for r in reps if r["status"] != "open"]
        body += f'<h2>Erledigt <span class="count">{len(done)}</span></h2>'
        if done:
            body += ('<table class="list"><tr><th>Theme</th><th>Grund</th><th>Text</th><th>Von</th><th>Gemeldet</th>'
                     '<th>Ergebnis</th><th>Durch</th></tr>' + "".join(
                         f'<tr><td>{esc(title(r["theme"]))} <span class="id">{esc(r["theme"])}</span></td>'
                         f'<td>{esc(REPORT_REASONS.get(r["reason"], r["reason"]))}</td><td class="muted">{esc(r.get("text", ""))}</td>'
                         f'<td class="muted">{esc(r.get("login") or "anonym")}</td><td class="muted">{esc(r["at"][:10])}</td>'
                         f'<td><span class="pill {"rejected" if r["status"] == "removed" else "approved"}">'
                         f'{"entfernt" if r["status"] == "removed" else "erledigt"}</span></td>'
                         f'<td class="muted">{esc(r.get("handled_by", ""))}</td></tr>' for r in done[:200]) + "</table>")
        else:
            body += '<p class="muted">Noch nichts.</p>'
        self.html(200, page("Meldungen", body, s, "reports"))

    def catalog_sub(self, tid):
        """Ein veröffentlichtes Theme in der Form einer Einreichung (für „Angaben bearbeiten“).
        Die Angaben kommen frisch aus meta/, damit gerade Gespeichertes gleich dasteht."""
        entry = next((e for e in published_entries() if e.get("id") == tid), None)
        if not entry or not THEME_ID.match(tid):
            return None
        if CFG.bot_token:
            try:
                _, cur = http_json("GET", f"{CFG.github_api}/repos/{CFG.repo}/contents/meta/{tid}.json"
                                          f"?ref={CFG.branch}", token=CFG.bot_token)
                entry = dict(entry, **json.loads(base64.b64decode(cur["content"]).decode("utf-8")))
            except (GitHubError, OSError, KeyError, ValueError) as e:
                log("meta nicht lesbar:", tid, e)
        return {"theme_id": tid, "status": "approved", "title": entry.get("title", ""),
                "description": entry.get("description", ""), "tags": entry.get("tags", []),
                "category": entry.get("category", ""), "categories": entry.get("categories", []),
                "details": entry.get("details", {}), "preview": entry.get("preview", "")}

    def admin_theme(self, s, tid, q):
        sub = self.catalog_sub(tid)
        if not sub:
            return self.send(404, "Nicht gefunden")
        c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
        note = ('<div class="callout new">Gespeichert. Der Katalog baut sich in ein, zwei Minuten neu.</div>'
                if "gespeichert" in q else "")
        body = (f'<a class="back" href="/admin/katalog">← Katalog</a><div class="titlebar"><h1>{esc(sub["title"])}</h1></div>'
                f'{note}<div class="layout"><div><div class="hero"><img src="{esc(raw_url(sub["preview"]))}" alt="Vorschau">'
                f'</div></div><aside class="side">{edit_box(sub, "", c, f"/admin/theme/{tid}/edit")}</aside></div>')
        self.html(200, page(sub["title"], body, s, "catalog"))

    def admin_theme_edit(self, s, tid, f):
        sub = self.catalog_sub(tid)
        if not sub:
            return self.send(404, "Nicht gefunden")
        apply_edit(sub, f)
        try:
            update_meta(sub, s["login"])
        except (GitHubError, OSError, KeyError, ValueError) as e:
            log("Katalog-Änderung fehlgeschlagen:", tid, e)
            return self.html(409, page("Fehler", f"<p>Ändern im Katalog ging nicht: {esc(e)}</p>"
                                                 f"<p><a href='/admin/theme/{esc(tid)}'>Zurück</a></p>", s))
        log("Angaben geändert:", tid, "von", s["login"])
        self.redirect(f"/admin/theme/{tid}?gespeichert=1")

    def admin_catalog(self, s):
        """Feste Regeln über alle veröffentlichten Themes. Geändert wird hier nichts."""
        entries = [e for e in published_entries() if THEME_ID.match(e.get("id", ""))]
        twins = ruleslib.same_titles(entries)
        rows, missing, n = [], 0, {"rejected": 0, "warn": 0, "approved": 0}
        for e in entries:
            tid = e["id"]
            found = catalog_findings(e)
            if found is None:
                missing += 1
                continue
            # Text im Bild: Beim Freigeben hat das schon jemand gesehen.
            found = [f for f in found if f["code"] != "words"]
            ai = AI_REPORTS.get("p-" + tid, e.get("sha256"))
            if ai:
                found = found + [dict(f, text="KI: " + f["text"]) for f in ai["findings"]]
            if tid in twins:
                found = found + [ruleslib.finding(ruleslib.UNSURE, "title", f"Gleicher Titel wie {', '.join(twins[tid])}")]
            n[verdict(found)[0]] += 1
            rows.append((e, found))
        rows.sort(key=lambda r: (verdict(r[1])[0] != "rejected", -len(r[1]), str(r[0].get("title", "")).lower()))
        body = ('<div class="stats">'
                f'<div class="stat bad"><b>{n["rejected"]}</b><span>mit Problem</span></div>'
                f'<div class="stat warn"><b>{n["warn"]}</b><span>mit Warnung</span></div>'
                f'<div class="stat ok"><b>{n["approved"]}</b><span>passt</span></div></div>'
                '<p class="muted">Feste Regeln über alle veröffentlichten Themes. Hier wird nichts von selbst geändert '
                'oder entfernt.</p>')
        if missing:
            body += f'<p class="muted">{missing} Themes werden noch geladen und erscheinen in Kürze.</p>'
        if rows:
            body += '<table class="list"><tr><th></th><th>Theme</th><th>Befunde</th></tr>' + "".join(
                f'<tr><td><img loading="lazy" width="110" src="{esc(raw_url(e.get("preview") or ""))}" alt=""></td>'
                f'<td><b>{esc(e.get("title", ""))}</b> <span class="muted">{esc(e.get("width"))} × {esc(e.get("height"))}</span><br><code>{esc(e["id"])}</code><br>{verdict_pill(f)}'
                + f'<br><a class="small" href="/admin/theme/{esc(e["id"])}">Angaben ändern</a>'
                + f'</td><td>{findings_list(f)}</td></tr>' for e, f in rows) + "</table>"
        self.html(200, page("Katalog", body, s, "catalog"))

    def admin_terms(self, s, q, problems=()):
        groups = terms_groups()
        loose = unassigned_answers(published_cached(), groups)
        c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
        opts = '<option value="">Neue Gruppe</option>' + "".join(
            f'<option value="{esc(g["id"])}">{esc(group_title(g))}</option>'
            for g in sorted(groups, key=lambda g: group_title(g).lower()))

        def group_form(g, open_=False):
            gid = g.get("id", "")
            names = g.get("names", {})
            fields = "".join(
                f'<div><label class="small muted">{esc(termslib.LANG_NAMES[l])} <code>{l}</code></label>'
                f'<input type="text" name="name_{l}" maxlength="60" value="{esc(names.get(l, ""))}"></div>'
                for l in termslib.LANGS)
            head = (f'<b>{esc(group_title(g))}</b> <span class="muted small">'
                    f'{esc(", ".join(list(names.values())[1:] + g.get("aliases", []))[:140])}</span>'
                    if gid else "<b>Neue Gruppe anlegen</b>")
            dele = (f'<button type="submit" class="bad" formaction="/admin/begriffe/loeschen">Gruppe löschen</button>'
                    if gid else "")
            return (f'<details class="tgrp"{" open" if open_ else ""}><summary>{head}</summary>'
                    f'<form method="post" action="/admin/begriffe/speichern">{c}<input type="hidden" name="id" value="{esc(gid)}">'
                    f'<div class="tnames">{fields}</div>'
                    '<label class="small muted">Weitere Schreibweisen (Komma oder neue Zeile; auch Denglisch, Tippvarianten)</label>'
                    f'<textarea name="aliases" rows="2" maxlength="2400">{esc(", ".join(g.get("aliases", [])))}</textarea>'
                    f'<div class="dbtn">{dele}<button>Speichern</button></div></form></details>')

        body = ('<h2>Begriffe</h2><p class="muted">Dieselbe Sache in mehreren Sprachen und Schreibweisen '
                '(„Dunkelblau“, „dark blue“, „navy“). In „Entdecken“ findet die Suche dann jede davon, '
                'Filter zählen sie zusammen und angezeigt wird der Name in der Sprache des Nutzers '
                '(sonst Englisch, sonst wie getippt). Was Nutzer eintragen, bleibt unverändert; Eigennamen '
                '(Spiele, Figuren) brauchen meist keine Gruppe. Änderungen erscheinen nach dem nächsten '
                'Katalog-Bau (wenige Minuten).</p>')
        if problems:
            body += '<div class="err">' + "<br>".join(esc(x) for x in problems) + "</div>"
        body += f'<h2>Ohne Gruppe <span class="count">{len(loose)}</span></h2>'
        if loose:
            body += ('<table class="list"><tr><th>Antwort / Stichwort</th><th>Frage</th><th>Themes</th><th>Zuordnen</th></tr>'
                     + "".join(
                         f'<tr><td>{esc(x)}</td><td class="muted">'
                         f'{esc(", ".join(DETAIL_LABELS.get(k, "Stichwort") for k in sorted(keys)))}</td><td>{n}</td>'
                         f'<td><form method="post" action="/admin/begriffe/zuordnen" class="tassign">{c}'
                         f'<input type="hidden" name="value" value="{esc(x)}"><select name="group">{opts}</select>'
                         '<button class="ghost">Zuordnen</button></form></td></tr>' for x, n, keys in loose[:300])
                     + "</table>")
        else:
            body += '<p class="muted">Alles zugeordnet.</p>'
        body += f'<h2>Gruppen <span class="count">{len(groups)}</span></h2>'
        body += group_form({}, open_=not groups)
        focus = (q.get("g") or [""])[0]
        body += "".join(group_form(g, g["id"] == focus) for g in sorted(groups, key=lambda g: group_title(g).lower()))
        self.html(200, page("Begriffe", body, s, "terms"))

    def admin_terms_action(self, s, action, f):
        with TERMS_LOCK:
            groups = [dict(g) for g in terms_groups(max_age=0)]
            gid = f.get("id", "") or f.get("group", "")
            if action == "zuordnen":
                value = termslib.text(f.get("value", ""))
                if not value:
                    return self.redirect("/admin/begriffe")
                g = next((g for g in groups if g["id"] == gid), None)
                if g:
                    g["aliases"] = list(g.get("aliases", [])) + [value]
                    what = f"„{value}“ zu {gid}"
                else:
                    gid = termslib.make_id(value, {g["id"] for g in groups})
                    groups.append({"id": gid, "names": {}, "aliases": [value]})
                    what = f"neue Gruppe {gid}"
            elif action == "loeschen":
                groups = [g for g in groups if g["id"] != gid]
                what = f"{gid} gelöscht"
                gid = ""
            else:
                names = {l: termslib.text(f.get("name_" + l, "")) for l in termslib.LANGS}
                names = {k: v for k, v in names.items() if v}
                aliases = [termslib.text(a) for a in re.split(r"[,\n]", f.get("aliases", "")) if termslib.text(a)]
                if not gid:
                    first = next(iter(names.values()), "") or (aliases or [""])[0]
                    if not first:
                        return self.redirect("/admin/begriffe")
                    gid = termslib.make_id(names.get("en") or first, {g["id"] for g in groups})
                    groups.append({"id": gid})
                for g in groups:
                    if g["id"] == gid:
                        g.update(names=names, aliases=aliases)
                what = f"{gid} gespeichert"
            try:
                problems = save_terms(groups, f"Begriffe: {what} ({s['login']})")
            except (GitHubError, OSError) as e:
                problems = [f"Speichern ging nicht: {e}"]
        if problems:
            return self.admin_terms(s, {"g": [gid]}, problems)
        log("Begriffe:", what, "von", s["login"])
        self.redirect(f"/admin/begriffe?g={urllib.parse.quote(gid)}" if gid else "/admin/begriffe")

    def admin_report_action(self, s, action, f):
        tid = f.get("theme", "")
        if not THEME_ID.match(tid):
            return self.redirect("/admin/meldungen")
        if action == "erledigt":
            n = REPORTS.close_theme(tid, s["login"], "done")
            log("Meldungen erledigt:", tid, n, "von", s["login"])
            return self.redirect("/admin/meldungen")
        reason = clean(f.get("reason", ""), 300)
        if not reason:
            return self.redirect("/admin/meldungen")
        try:
            remove_theme(tid, s["login"], reason)
        except (GitHubError, OSError, KeyError, ValueError) as e:
            log("Entfernen fehlgeschlagen:", tid, e)
            return self.html(409, page("Fehler", f"<p>Entfernen ging nicht: {esc(e)}</p>"
                                                 "<p><a href='/admin/meldungen'>Zurück</a></p>", s))
        for x in STORE.all():
            if x.get("theme_id") == tid:
                x.update(status="removed", reason=f"Entfernt: {reason}", decided_by=s["login"], decided_at=now_iso())
                STORE.save(x)
        n = REPORTS.close_theme(tid, s["login"], "removed", reason)
        log("Theme entfernt:", tid, "von", s["login"], f"({n} Meldungen)")
        discord(CFG.discord_reports, f"Theme entfernt: {tid}", reason, [("Durch", s["login"], True)], color=0x4E5058)
        self.redirect("/admin/meldungen")

    def admin_detail(self, s, sid, q=None):
        sub = STORE.get(sid)
        if not sub:
            return self.send(404, "Nicht gefunden")
        rows = [("Von", f"<a href='https://github.com/{esc(sub['login'])}' rel='noreferrer' target='_blank'>{esc(sub['login'])}</a>"),
                ("Eingereicht", f"{esc(sub['created'][:16].replace('T', ' '))} <span class='muted'>({ago(sub['created'])})</span>"),
                ("Display", f"{esc(sub.get('display') or 'beliebig')} · {sub.get('width')}×{sub.get('height')}"),
                ("Lizenz", esc(sub["license"])), ("Größe", size_text(sub["size"])),
                *([("Umgewandelt aus", esc(sub["ported_from"])),
                   ("Original von", esc(sub.get("original_author", "")))] if sub.get("ported_from") else []),
                *([("Fork von", fork_html(sub["fork_of"]))] if sub.get("fork_of") else []),
                ("Stichwörter", esc(", ".join(sub.get("tags", []))) or "<span class='muted'>–</span>"),
                ("Kategorie", esc(cats_text(sub, "")) or "<span class='muted'>automatisch</span>"),
                *[(esc(DETAIL_LABELS.get(k, k)), esc(show_values(k, v))) for k, v in sub.get("details", {}).items()],
                ("SHA-256", f"<code>{esc(sub['sha256'][:16])}…</code>")]
        if sub.get("theme_id"):
            rows.append(("Kennung", f"<code>{esc(sub['theme_id'])}</code>"))
            d, fav = STATS.get(sub["theme_id"]) if STATS else (0, 0)
            up, down = (VOTES.counts(sub["theme_id"])[:2]) if VOTES else (0, 0)
            rows.append(("Zahlen", f"{d} Downloads · {fav} Favoriten · {up} Likes · {down} Dislikes"))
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
            found = rule_findings(STORE.theme_path(sid), sub)
            if found is not None:
                side += (f'<div class="box"><h3>Automatische Prüfung</h3><p style="margin:0 0 8px">{verdict_pill(found)}</p>'
                         + findings_list(found)
                         + '<p class="muted small" style="margin:8px 0 0">Feste Regeln, keine KI. Texte und Logos, die im '
                           'Bild stecken, sehen sie nicht. Entscheiden musst du.</p></div>')
            side += ai_box("s-" + sid, sub.get("sha256"))
            dups = duplicates_of(sub, STORE.all())
            if dups:
                side += ("<div class='callout dup'><b>Duplikat.</b> Genau dieses Theme gibt es schon "
                         "(gleicher Inhalt, nur Name oder Vorschaubild können anders sein):<ul>"
                         + "".join(f"<li><a href='{esc(u)}'>{esc(t)}</a></li>" if u else f"<li>{esc(t)}</li>"
                                   for t, u in dups) + "</ul></div>")
            news = news_of(sub, published_cached())
            if news:
                side += ("<div class='callout new'><b>Neu im Katalog.</b> Diese Einreichung führt etwas ein, "
                         "das es noch bei keinem Theme gibt. Bitte Schreibweise prüfen, sonst entstehen "
                         "doppelte Filter in „Entdecken“.<div class='chips' style='margin-top:6px'>"
                         + news_chips(news) + "</div></div>")
            c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
            side += edit_box(sub, sid, c)
            side += ('<div class="box"><h3>Entscheidung</h3><p class="muted small">Änderungen oben werden dabei '
                     'mitgespeichert.</p><div class="acts">'
                     '<button type="button" class="ok wide" data-dlg="dlg-ok">Freigeben …</button>'
                     '<button type="button" class="bad wide" data-dlg="dlg-no">Ablehnen …</button>'
                     '<button type="button" class="ghost wide" data-dlg="dlg-ban">Ablehnen und Konto sperren …</button>'
                     '</div></div>' + decide_dialogs(sub, sid, c))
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
        queue = review_queue() if sub["status"] == "pending" else []
        bar = review_bar([f"/admin/s/{x}" for x in queue], queue.index(sid), "Theme") if sid in queue \
            else '<a class="back" href="/admin">← Übersicht</a>'
        body = (bar + publish_flash(q or {}) + f'<div class="titlebar"><h1>{esc(sub["title"])}</h1>'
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
        apply_edit(sub, f)
        if live:
            try:
                update_meta(sub, s["login"])
            except (GitHubError, OSError, KeyError, ValueError) as e:
                log("Katalog-Änderung fehlgeschlagen:", sid, e)
                return self.html(409, page("Fehler", f"<p>Ändern im Katalog ging nicht: {esc(e)}</p>"
                                                     f"<p><a href='/admin/s/{sid}'>Zurück</a></p>", s))
            theme_post(sub, sub["theme_id"], updated=True)
        STORE.save(sub)
        log("Angaben geändert:", sid, "von", s["login"])
        self.redirect(f"/admin/s/{sid}?gespeichert=1")

    def admin_action(self, s, sid, action, f):
        sub = STORE.get(sid)
        if not sub or sub["status"] != "pending":
            return self.redirect(f"/admin/s/{sid}")
        queue = review_queue()
        at = queue.index(sid) if sid in queue else 0
        # Erst alles danach, dann die übersprungenen davor.
        rest = queue[at + 1:] + queue[:at]
        reason = clean(f.get("reason", ""), 300)
        # Die Entscheidung schickt die Angaben mit: ungespeicherte Änderungen gehen nicht verloren.
        if "title" in f:
            apply_edit(sub, f)
            STORE.save(sub)
        if action == "approve":
            # Sofort zurück zur Übersicht; GitHub braucht oft einige Sekunden.
            sub.update(status="publishing", decided_by=s["login"], decided_at=now_iso())
            STORE.save(sub)
            threading.Thread(target=publish_bg, args=(sid, s["login"]), daemon=True).start()
            return self.redirect(self.review_next(rest, f"?frei={sid}"))
        else:
            if not reason:
                return self.redirect(f"/admin/s/{sid}?fehler=grund")
            sub.update(status="rejected", reason=reason)
            if action == "ban":
                secs = next((t for k, _, t in BAN_TIMES if k == f.get("dauer")), None)
                if secs is None:
                    return self.redirect(f"/admin/s/{sid}?fehler=dauer")
                STORE.ban({"id": sub["user_id"], "login": sub["login"]}, s["login"], reason, secs)
                for other in STORE.all():
                    if other["user_id"] == sub["user_id"] and other["status"] == "pending" and other["id"] != sid:
                        other.update(status="rejected", reason="Konto gesperrt", decided_by=s["login"], decided_at=now_iso())
                        STORE.save(other)
                        STORE.drop_file(other["id"])
            log("abgelehnt:" if action == "reject" else "gesperrt:", sid, sub["login"], "von", s["login"])
        sub.update(decided_by=s["login"], decided_at=now_iso())
        STORE.save(sub)
        STORE.drop_file(sid)
        self.redirect(self.review_next(rest))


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
    global STORE, VOTES, DISPLAYS, REPORTS, STATS, AI_REPORTS, EXTRACTS
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    STORE = Store(CFG.data)
    VOTES = Votes(CFG.data)
    REPORTS = Reports(CFG.data)
    DISPLAYS = DisplayReports(CFG.data)
    STATS = Stats(CFG.data)
    AI_REPORTS = AiReports(CFG.data)
    EXTRACTS = Extracts(CFG.data)
    drop_false_origin(STORE)
    drop_size_suffixes(STORE)
    add_languages(STORE)
    for x in STORE.all():
        if x["status"] == "publishing":
            log("Freigabe unterbrochen (Neustart), wartet wieder:", x["id"])
            for k in ("decided_by", "decided_at"):
                x.pop(k, None)
            x["status"] = "pending"
            STORE.save(x)
    if ENV_LOADED:
        log(f"{ENV_LOADED} Einstellungen aus {ENV_FILE} gelesen")
    log("Discord:", "Themes " + ("an" if CFG.discord_themes else "aus") + ", Meldungen "
        + ("an" if CFG.discord_reports else "aus"))
    missing = [n for n, v in (("GITHUB_CLIENT_ID", CFG.client_id), ("GITHUB_CLIENT_SECRET", CFG.client_secret),
                              ("GITHUB_BOT_TOKEN", CFG.bot_token), ("PUBLIC_URL", CFG.public_url)) if not v]
    if missing:
        log("Achtung, nicht gesetzt:", ", ".join(missing), "– Teilen oder Dashboard gehen dann nicht.")
    try:
        import jsonschema  # noqa: F401,PLC0415
    except ImportError:
        log("Achtung: jsonschema fehlt, theme.json wird nicht gegen das Schema geprüft.")
    srv = Server((CFG.host, CFG.port), Handler)
    threading.Thread(target=catalog_loop, daemon=True).start()
    log(f"Display Engine Share {VERSION} hört auf {CFG.host}:{CFG.port}, Repo {CFG.repo}, "
        f"Daten in {CFG.data}, {sum(s['status'] == 'pending' for s in STORE.all())} wartend")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
