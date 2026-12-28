# SPDX-License-Identifier: GPL-3.0-or-later
"""Display Engine – Acceptance of custom themes and review dashboard.

Runs as a single Python process (standard library only, plus optionally `jsonschema`), roughly in
a Pterodactyl container. Process:

1. The Display Engine logs in via GitHub device code and uploads a theme
   (`POST /api/submissions`). The server checks the GitHub account and the file and stores it
   in `DATA_DIR`. Nothing is public afterwards.
2. Administration logs in to the dashboard (`/admin`) with GitHub, sees the preview, every
   image, video and sound as well as all texts, and approves, rejects or blocks.
3. Approving writes theme, preview and entry with a bot key into the theme repository.
   There a workflow rebuilds `index.json`; from then on the theme appears in "Discover".
4. Likes and dislikes (`/api/votes`): reading is allowed for everyone, voting only with GitHub login,
   one vote per account and theme.

Settings via environment variables, see `server/README.md`.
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
    """Reads `NAME=value` lines (e.g. `server.env` in the main directory). Real environment variables
    take precedence. Needed because Pterodactyl only passes on the variables of the egg."""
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
    """Only genuine Discord webhook URLs; anything else is ignored. The URL is secret and
    therefore never appears in the log."""
    if url and not re.match(r"^https://(discord\.com|discordapp\.com)/api/webhooks/\d+/[\w-]+$", url):
        print("Note: a DISCORD_WEBHOOK_* is not a discord.com/api/webhooks URL and is ignored",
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
        # Key of the review worker (tools/worker.py); empty: no access.
        self.worker_key = env("WORKER_KEY")
        if self.worker_key and len(self.worker_key) < 40:
            print("Note: WORKER_KEY is shorter than 40 characters and is ignored", file=sys.stderr)
            self.worker_key = ""
        # Do not keep themes and preview images in the container. Automatically under Pterodactyl.
        self.slim = env("SLIM_CHECKOUT", "1" if env("P_SERVER_UUID") else "0") == "1"
        self.github_api = env("GITHUB_API", "https://api.github.com")
        self.github_web = env("GITHUB_WEB", "https://github.com")
        # Discord: new and changed themes into one channel, reports into another.
        self.discord_themes = webhook(env("DISCORD_WEBHOOK_THEMES"))
        self.discord_reports = webhook(env("DISCORD_WEBHOOK_REPORTS"))


CFG = Config()
# One license for all themes: use, modify, redistribute, credit the author. Fixed categories, same
# identifiers as in the app.
CATEGORIES = {"gaming", "anime", "scifi", "film", "music", "seasonal", "monitor", "minimal", "nature", "vehicles",
              "abstract", "other"}
# At most as many categories per theme (as MAX_CATEGORIES in store.rs).
MAX_CATEGORIES = 3
LICENSES = ["CC-BY-4.0"]
# Questionnaire when sharing, same keys as in the app (store.rs, QUESTIONS and COLORS).
DETAIL_KEYS = {"language", "game", "anime", "character", "franchise", "hardware", "style", "motif", "brand", "model",
               "subject", "artist", "occasion", "color", "accent"}
COLORS = {"black", "white", "red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink", "magenta", "brown",
          "gray", "gold", "silver", "beige", "colorful"}
# Questions per category (as QUESTIONS in store.rs); plus "color" for all.
QUESTIONS = {"gaming": ["game", "character"], "anime": ["anime", "character"],
             "scifi": ["franchise", "character"], "monitor": ["hardware"], "minimal": ["style"],
             "nature": ["motif"], "vehicles": ["brand", "model"], "abstract": ["style"],
             "film": ["franchise", "character"], "music": ["artist"], "seasonal": ["occasion"],
             "other": ["subject"]}
DETAIL_LABELS = {"game": "Game", "anime": "Anime", "character": "Figure / object", "franchise": "Series",
                 "hardware": "Hardware", "style": "Style", "motif": "Motif", "brand": "Brand",
                 "model": "Model", "subject": "Theme", "artist": "Artist", "occasion": "Occasion",
                 "color": "Main colors",
                 "accent": "Accent colors", "language": "Language"}
# Questions that exist for every category.
COMMON_KEYS = ["language", "color", "accent"]
CATEGORY_LABELS = {"gaming": "Gaming", "anime": "Anime", "scifi": "Sci-Fi", "film": "Film & TV",
                   "music": "Music", "seasonal": "Seasonal", "monitor": "System monitor",
                   "minimal": "Minimal", "nature": "Nature", "vehicles": "Vehicles", "abstract": "Abstract",
                   "other": "Other"}


def clean_categories(values):
    """Known categories in order, without duplicates, at most MAX_CATEGORIES;
    "Other" only alone."""
    out = []
    for c in values:
        c = (c or "").strip()
        if c in CATEGORIES and c not in out:
            out.append(c)
    if len(out) > 1:
        out = [c for c in out if c != "other"]
    return out[:MAX_CATEGORIES]


def cats_of(sub):
    """Categories of a submission (older ones only have "category")."""
    return clean_categories(sub.get("categories") or [sub.get("category", "")])


def cats_text(sub, empty="automatisch"):
    return ", ".join(CATEGORY_LABELS[c] for c in cats_of(sub)) or empty


def questions_of(cats):
    """Questions of all categories, each one once."""
    keys = []
    for c in cats:
        keys += [k for k in QUESTIONS.get(c, []) if k not in keys]
    return keys


# Color names → fixed key (otherwise the color stays free text).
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

# Reasons for "report theme" (same keys as in the app).
REPORT_REASONS = {"copyright": "Third-party content / copyright", "offensive": "Offensive or insulting",
                  "broken": "Does not work", "spam": "Spam or advertising", "other": "Something else"}

# Ban durations in the dashboard: (key, text, seconds; 0 = permanent).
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
    """GitHub did not respond (network, timeout, 5xx, rate limit).
    Says nothing about the key: the app must therefore not sign out."""


class UserCache:
    """GitHub access token → account, cached for 6 hours (only the hash of the token).

    Only if GitHub explicitly rejects the token (401) is it considered invalid. If GitHub
    cannot be queried, an expired entry still helps; otherwise `GitHubDown` is returned."""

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


# -------------------------------------------------------------------------------------- Storage

class Store:
    """Submissions under DATA_DIR/submissions/<id>/ (theme.detheme, info.json)."""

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
        """A block applies until `until` (ISO, UTC); without `until` it is permanent."""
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
    """Reports from "Discover" under DATA_DIR/reports.json. Status: open, done (resolved,
    theme stays) or removed (theme removed)."""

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
        """Close all open messages of a theme; returns the number."""
        n = 0
        with self.lock:
            for r in self.items:
                if r["theme"] == tid and r["status"] == "open":
                    r.update(status=status, handled_by=by, handled_at=now_iso(), note=note)
                    n += 1
            self._save()
        return n


class DisplayReports:
    """Answers to "Does everything look correct on your display?" under DATA_DIR/displays.json."""
    # Answers do not mark anything as reviewed automatically; only whoever reads the dashboard
    # decides that.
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
        """False when the list is full, second response to the model or to too many models per address."""
        with self.lock:
            mine = [r["model"] for r in self.items if r["ip_hash"] == item["ip_hash"]]
            if len(self.items) >= self.LIMIT or item["model"] in mine or len(mine) >= self.PER_ADDRESS:
                return False
            self.items.append(item)
            self._save()
            return True

    def drop(self, model):
        """Discard responses to a model (nonsense); the app then asks again."""
        with self.lock:
            self.items = [r for r in self.items if r["model"] != model]
            self._save()

    def _save(self):
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(self.items, indent=2, ensure_ascii=False))
            os.replace(tmp, self.path)


def address_key(ip):
    """Hashed address; for IPv6 the /64 network counts, otherwise everyone could have an arbitrary number."""
    if ":" in ip:
        try:
            ip = str(ipaddress.ip_network(ip.split("%")[0] + "/64", strict=False).network_address)
        except ValueError:
            pass
    return hashlib.sha256(("de:" + ip).encode()).hexdigest()[:16]


MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,59}$")
DISPLAY_FIELDS = ("vendor", "name", "family", "usb", "firmware", "framebuffer", "rotation", "app", "os")


# Version of the review (as VERSION in tools/worker.py). Higher: old reports no longer count.
AI_VERSION = 2


class AiReports:
    """Reports from the inspection Worker in DATA_DIR/ai.json: task → {sha256, at, findings}. The task is
    "s-<submission>" or "p-<identifier>". A report is valid only for exactly this file."""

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
            # Reports from older workers no longer count: everything is reviewed anew.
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
    """What the worker is allowed to view: pending submissions (oldest first), then published
    Themes. [(Order, Details)]"""
    out = [("s-" + s["id"], s) for s in reversed(STORE.all())
           if s["status"] == "pending" and os.path.exists(STORE.theme_path(s["id"]))]
    return out + [("p-" + e["id"], e) for e in published_cached() if THEME_ID.match(e.get("id", ""))]


def job_data(job, entry):
    """Theme file of an order, None if GitHub is not currently providing it."""
    if job.startswith("p-"):
        return published_theme(entry)
    with open(STORE.theme_path(entry["id"]), "rb") as f:
        return f.read()


def published_theme(entry):
    """File of a published theme: from the checkout, otherwise from GitHub. Only with the
    checksum from the catalog."""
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
            log("Theme not loadable:", tid, type(e).__name__)
            return None
    return data if hashlib.sha256(data).hexdigest() == want else None


class Extracts:
    """Small extracts of published themes in DATA_DIR/katalog/<identifier>.json: theme.json,
    font names and fingerprint. This allows rules and duplicate search to run without the large files."""

    def __init__(self, root):
        self.dir = os.path.join(root, "katalog")
        os.makedirs(self.dir, exist_ok=True)
        self.fps = {}

    def fp(self, entry):
        """Fingerprint, remembered in storage: The overview queries it per submission for all themes."""
        key = (entry.get("id"), entry.get("sha256"))
        if key not in self.fps:
            x = self.get(entry)
            if not x:
                return None
            self.fps[key] = x.get("fp")
        return self.fps[key]

    def get(self, entry):
        """Excerpt of the current version or None."""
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
        """Create missing excerpts, delete excerpts of removed themes. Reports how many are still missing."""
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
    """A sentence for the record: which folders take up how much space."""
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
    """In the background: first create excerpts (still from the local files), then slim down the
    folder, then check for new themes every quarter hour."""
    first = True
    while True:
        try:
            missing = EXTRACTS.fill()
            if first and CFG.slim:
                log("Storage space:", slimlib.slim(ROOT, CFG.branch))
            if first:
                log("Used:", disk_report(ROOT))
            first = False
            if missing:
                log(missing, "Themes could not yet be loaded for the catalog check")
        except Exception as e:  # noqa: BLE001 - die Prüfung ist Beiwerk, der Server läuft weiter
            log("Catalog maintenance:", type(e).__name__, e)
            first = False
        time.sleep(900)


# Only these fields are sent to the worker: no account, no IP.
WORKER_FIELDS = ("title", "description", "tags", "categories", "details")


def clean_suggestions(raw):
    """Worker suggestions: {"field", "value"}; only known fields and values."""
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
    """Worker follow-up questions: {"field", "text", "options"}; only known fields."""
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
    """Worker findings: only known stages, short texts. None: invalid."""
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
                # Forget only expired entries, then the oldest ones: with many addresses all
                # counters could otherwise be reset to zero.
                self.hits = {k: x for k, x in self.hits.items() if x and x[-1] > t - 3600}
                for k in sorted(self.hits, key=lambda k: self.hits[k][-1])[:max(0, len(self.hits) - 15000)]:
                    del self.hits[k]
            return True


SUBMIT_RATE = RateLimit(30)
WORKER_FAILS = RateLimit(20)
# An upload needs up to 96 MB of unpacked RAM.
UPLOADS = threading.BoundedSemaphore(2)
API_RATE = RateLimit(600)
VOTE_RATE = RateLimit(300)
REPORT_RATE = RateLimit(20)


MAX_VALUES = 6


def detail_values(v):
    """Multiple answers to a question are comma-separated in a single text ("Naruto, One Piece")."""
    return [x.strip() for x in v.split(",") if x.strip()]


def color_key(x):
    """Known color ("Rot", "red") → key, otherwise the text."""
    f = fold(x)
    for k, names in COLOR_NAMES.items():
        if f == fold(k) or f in (fold(n) for n in names):
            return k
    return x


def clean_details(raw):
    """Answers from the questionnaire: only known keys, at most MAX_VALUES short
    answers per question (duplicates are dropped); known colors as keys."""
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


# ------------------------------------------------------------------------------- Ratings

TREND_DAYS = 30


class Votes:
    """Likes/Dislikes in DATA_DIR/votes.json: Theme → {GitHub account ID: [1 or -1, Unix time]}.
    Older files contain only the number (without time); such votes do not count toward the trend."""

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
        """[Likes, Dislikes, Likes of the last 30 days, Dislikes of the last 30 days]"""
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
                # Same vote again: timestamp stays (otherwise the trend could be manipulated).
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
    """Anonymous numbers in DATA_DIR/stats.json: Theme → {"d": [...], "f": [...]} with truncated
    hashes of random installation identifiers (no account, no IP). Each installation counts once
    per theme as a download and at most once as a favorite."""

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
    """Identifiers of published themes: meta/ in the checkout, own releases and index.json on
    GitHub (fetched at most every 10 minutes). Only what exists can be evaluated."""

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
    """Comparison key for answers: without upper/lowercase, accents, spaces and punctuation."""
    s = s.lower().replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if c.isalnum())


def published_entries():
    """Published themes (meta/ in the checkout and index.json on GitHub), once per identifier."""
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
    """published_entries(), refreshed at most every two minutes (the overview loads often)."""
    if time.time() - _PUBLISHED["t"] > max_age:
        _PUBLISHED["v"] = published_entries()
        _PUBLISHED["t"] = time.time()
    return _PUBLISHED["v"]


def fork_of(meta, entries):
    """Template for a fork from meta.fork_of. If the identifier exists in "Discover", take the title
    and author from there (not the details in the theme); otherwise only the given name remains."""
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
    """What the submission newly introduces: categories without a published theme and
    answers that do not yet exist for any theme (e.g. a new game). [(Art, Text)]"""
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
    """Contents of a theme without preview images and without "meta" (name, author): identical, if
    someone submits the same theme again just renamed or repacked. None: broken."""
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
    """theme_fingerprint of a file, cached by path and modification time."""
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
    """Same themes: published ones (themes/ in the checkout) and other submissions that
    still have a file. [(Text, Link)]"""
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
            # Already found under themes/? Then do not name it twice.
            if x.get("theme_id") and any(x["theme_id"] in t for t, _ in out):
                continue
            out.append((f"„{x['title']}“ by {x['login']} ({status_text(x['status'])})", f"/admin/s/{x['id']}"))
    return out


_RULES_CACHE = {}


def rule_findings(path, entry):
    """Findings of the fixed rules (tools/rules.py), cached by file and details."""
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
    """Findings of the fixed rules for a published theme; None: excerpt still missing."""
    x = EXTRACTS.get(entry)
    if not x:
        return None
    if x["theme"] is None:
        return [ruleslib.finding(ruleslib.PROBLEM, "broken", f"Theme could not be checked ({x['fonts'][0][1]}).")]
    return ruleslib.check_extract(lambda: (x["theme"], x["fonts"]), entry)


def verdict(found):
    """(CSS class, text) of the overall assessment."""
    if any(f["level"] == ruleslib.PROBLEM for f in found):
        return "rejected", "Problem"
    return ("warn", "Warnung") if found else ("approved", "Regeln: passt")


def verdict_pill(found):
    """Problems (red) and warnings (yellow) counted separately; green if no findings."""
    if found is None:
        return ""
    groups = [("rejected", "Problem", [f for f in found if f["level"] == ruleslib.PROBLEM]),
              ("warn", "Warnung", [f for f in found if f["level"] != ruleslib.PROBLEM])]
    tip = lambda fs: esc("\n".join(f["text"] for f in fs))
    return "".join(f'<span class="pill {cls}" title="{tip(fs)}">{text} ({len(fs)})</span>'
                   for cls, text, fs in groups if fs) or '<span class="pill approved" title="">Regeln: passt</span>'


def ai_box(job, sha):
    """Worker report on the check page ("" without a configured worker and report)."""
    r = AI_REPORTS.get(job, sha)
    if not r and not CFG.worker_key:
        return ""
    if not r:
        return '<div class="box"><h3>Image check (AI)</h3><p class="muted" style="margin:0">Not viewed yet.</p></div>'
    found = r["findings"]
    pill = verdict_pill(found) if found else '<span class="pill approved">nothing found</span>'
    return (f'<div class="box"><h3>Image check (AI)</h3><p style="margin:0 0 8px">{pill} '
            f'<span class="muted small">{ago(r["at"])}</span></p>{findings_list(found)}'
            '<p class="muted small" style="margin:8px 0 0">Local AI, can be wrong and overlook something.</p></div>')


def findings_list(found):
    return '<ul class="finds">' + "".join(
        f'<li class="{f["level"]}"><b>{"Problem" if f["level"] == ruleslib.PROBLEM else "Warning"}</b> {esc(f["text"])}</li>'
        for f in found) + "</ul>"


def dup_chips(dups):
    return "".join(f'<span class="chip dup" title="{esc(t)}">⧉ Duplicate</span>' for t, _ in dups[:1])


def news_chips(news):
    return "".join(f'<span class="chip new" title="Does not exist for any published theme yet">'
                   f'★ {esc(a)}: {esc(t)}</span>' for a, t in news)


def existing_answers(entries=None):
    """Number of answers per question for published themes: {key: {fold(answer): answer}}."""
    out = {}
    for e in published_entries() if entries is None else entries:
        for k, v in (e.get("details") or {}).items():
            if isinstance(v, str):
                for x in detail_values(v):
                    out.setdefault(k, {}).setdefault(fold(x), x)
    return out


def answer_stats(entries):
    """For the tag selection on the review page: per question (and "tags") [answer, number of themes, likes],
    colors in German; known colors are always available for selection."""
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
    """Which parent answers an answer belongs to: {"character": {"kirby":
    ["game:kirbyplanetrobobot"]}}. That way the check page (like the app) only suggests characters for a game or
    anime."""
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
    """Same answer written differently ("genshin impact", "Genshin-Impact"): take the spelling
    of the already published theme, so that the filter in "Discover" doesn't break."""
    out = {}
    for k, v in details.items():
        out[k] = ", ".join(known.get(k, {}).get(fold(x), x) for x in detail_values(v))
    return out


# ---------------------------------------------------------------------------------- Terms

_TERMS = {"t": 0.0, "v": None}
TERMS_LOCK = threading.Lock()


def terms_groups(max_age=60):
    """Concept groups from terms.json in the repository (via the API, not the cache from raw.)."""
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
            log("terms.json not readable:", e)
            if _TERMS["v"] is not None:
                return _TERMS["v"]
    except (OSError, ValueError, AttributeError) as e:
        log("terms.json not readable:", e)
    _TERMS.update(t=time.time(), v=termslib.clean(groups)[0])
    return _TERMS["v"]


def save_terms(groups, msg):
    """Check groups and commit as terms.json. Reports the problems (empty: saved)."""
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
    """Answers and keywords of published themes without concept group:
    [(Text, number of themes, questions)], most frequent first. Known colors are missing (the app knows them)."""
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


# ----------------------------------------------------------------------------------- Release

def split_anim(data):
    """Takes preview.gif from the .detheme file: the animation is located in previews/, the theme file
    stays as is, just like older versions of Display Engine read it. Returns (Theme, GIF|None)."""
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
    """Write theme, preview and meta/<id>.json in one commit to the theme repository."""
    if not CFG.bot_token:
        raise GitHubError(0, "GITHUB_BOT_TOKEN missing")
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
        # "category" (first) for older app versions, "categories" for all.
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
    commit_files(files, f"Theme {tid} of {sub['login']} (published by {by})")
    return tid


def commit_files(files, msg):
    """Writes files (path, bytes) as a commit to the branch of the theme repository."""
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
    raise GitHubError(409, "main changed multiple times concurrently")


def discord(url, title, text="", fields=(), image="", link="", color=0x5865F2):
    """Send a message to a Discord webhook, in the background. Mentions no one (@everyone, roles)."""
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
                log("Discord message failed:", e.status)
                return
            except (OSError, ValueError) as e:
                log("Discord unreachable:", type(e).__name__)
                return

    threading.Thread(target=run, daemon=True).start()


def meta_link(tid):
    return f"{CFG.github_web}/{CFG.repo}/blob/{CFG.branch}/meta/{urllib.parse.quote(tid)}.json"


def theme_post(sub, tid, updated=False):
    """New or changed theme in the theme channel."""
    fields = [("Von", sub.get("author") or sub.get("login", ""), True),
              ("Category", cats_text(sub), True)]
    if sub.get("width"):
        fields.append(("Size", f'{sub["width"]}×{sub["height"]}', True))
    if sub.get("tags"):
        fields.append(("Keywords", ", ".join(sub["tags"][:12]), False))
    discord(CFG.discord_themes, ("Theme changed: " if updated else "New theme: ") + sub["title"],
            sub.get("description", ""), fields, raw_url(f"previews/{tid}.png"), meta_link(tid),
            0xF0B232 if updated else 0x23A55A)


def remove_theme(tid, by, reason):
    """Take a published theme from the repository (file, preview, animation, meta/).
    The workflow "index" then rebuilds the catalog."""
    if not CFG.bot_token:
        raise GitHubError(0, "GITHUB_BOT_TOKEN missing")
    if not THEME_ID.match(tid or ""):
        raise ValueError("invalid identifier")
    api = f"{CFG.github_api}/repos/{CFG.repo}"
    _, cur = http_json("GET", f"{api}/contents/meta/{tid}.json?ref={CFG.branch}", token=CFG.bot_token)
    entry = json.loads(base64.b64decode(cur["content"]).decode("utf-8"))
    paths = [f"meta/{tid}.json"]
    for k in ("file", "preview", "anim"):
        p = entry.get(k)
        if isinstance(p, str) and re.match(r"^(themes|previews)/[A-Za-z0-9_.-]+$", p) and ".." not in p:
            paths.append(p)
    commit_files([(p, None) for p in paths], f"Theme {tid} removed (by {by}): {reason[:120]}")
    return entry


def publish_bg(sid, by):
    """Background approval: The dashboard does not wait for GitHub. On an error
    the theme waits again, with the error as a notice."""
    sub = STORE.get(sid)
    try:
        with open(STORE.theme_path(sid), "rb") as fh:
            data = fh.read()
        tid = publish(sub, data, by)
    except (GitHubError, OSError, KeyError, ValueError) as e:
        log("Publishing failed:", sid, e)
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
    """Apply changed details of a released theme in meta/<id>.json. The catalog
    (index.json) is then rebuilt by the "index" workflow."""
    if not CFG.bot_token:
        raise GitHubError(0, "GITHUB_BOT_TOKEN missing")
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
                 f"Details of {tid} changed (by {by})")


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
  note.textContent = "Changes are saved automatically.";
  form.append(note);
  form.querySelector("button.save")?.remove();
  const state = () => new URLSearchParams(new FormData(form)).toString();
  // Published themes: every save is a commit, so wait longer.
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
      note.textContent = "Saving failed, retrying …";
      since = Date.now();
    }
    busy = false;
  }, 300);
}

// Review mode with the keyboard: arrow keys page through, Esc exits.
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
    """Small preview image for the table. Approved themes come from the repository (click
    loads the animation), pending ones from the server; rejected ones no longer have a file."""
    tid = x.get("theme_id")
    if x["status"] == "approved" and tid:
        png, gif = raw_url(f"previews/{tid}.png"), raw_url(f"previews/{tid}.gif")
    elif x["status"] == "publishing":
        png = gif = f'/admin/s/{x["id"]}/file?name=preview.png'
    else:
        return '<span class="tmb none" title="File deleted after the decision">–</span>'
    return (f'<button type="button" class="tmb" data-png="{esc(png)}" data-gif="{esc(gif)}" '
            f'data-title="{esc(x["title"])}" title="View preview"><img loading="lazy" src="{esc(png)}" alt=""></button>')


def done_table(done, tools):
    """Decided submissions as a table; searchable, filterable and sortable with `tools`."""
    bar = ""
    if tools:
        bar = ('<div class="toolbar"><span class="sbox"><input type="text" id="q" placeholder="Search: title, account, '
               f'category, reason …" autofocus>{icon("search")}</span>'
               '<select id="st"><option value="">All decisions</option><option value="approved">approved</option>'
               '<option value="rejected">rejected</option><option value="removed">removed</option></select>'
               f'<span class="muted small"><b id="n">{len(done)}</b> entries</span></div>')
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
    return (bar + '<table class="list" id="done"><thead><tr><th></th><th data-sort="1">Theme</th><th data-sort="1">By</th>'
            '<th data-sort="1">Category</th><th data-sort="1">Status</th><th data-sort="1">Decided</th>'
            '<th data-sort="1">By</th><th>Reason</th></tr></thead><tbody>' + rows + '</tbody></table>')


def esc(s):
    return html.escape(str(s), quote=True)


def ago(iso):
    """"5 min ago" from an ISO timestamp."""
    try:
        t = datetime.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    sec = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds())
    if sec < 60:
        return "just now"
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
    """Dash symbol as in the app (24×24)."""
    return (f'<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="{ICONS[name]}"/></svg>')


def oldest_pending(subs):
    """Pending submissions, oldest first."""
    return sorted((x for x in subs if x["status"] == "pending"), key=lambda x: x["created"])


def review_queue():
    """Order in review mode: as in the overview, albums stay together."""
    return [x["id"] for g in albums(oldest_pending(STORE.all())) for x in g]


def review_bar(stops, i, what):
    """Bar above the review page. `stops`: addresses in order, `i`: the current one."""
    def link(j, key, text):
        ok = 0 <= j < len(stops)
        return f'<a id="{key}" href="{stops[j] if ok else "#"}"{"" if ok else " class=off"}>{text}</a>'
    return (f'<div class="rbar"><b>Review mode</b><span class="pos">{what} {i + 1} of {len(stops)} · '
            f'oldest first</span><span class="sp"></span>{link(i - 1, "rprev", "← Back")}'
            f'{link(i + 1, "rnext", "Skip →")}<a id="rquit" href="/admin">Quit (Esc)</a></div>')


def publish_flash(q):
    """Notice about an approval running in the background."""
    sid = (q.get("frei") or [""])[0]
    x = STORE.get(sid) if SUB_ID.match(sid) else None
    if not x:
        return ""
    return (f'<div class="flash" data-poll="{x["id"]}"><span class="spin"></span><span class="ft">„{esc(x["title"])}“ '
            ' is being published in the background. You can continue directly.</span></div>')


def suggest_badge():
    n = len(AI_REPORTS.suggestions()) + sum(map(len, AI_REPORTS.questions().values())) if AI_REPORTS else 0
    return f'<span class="nb">{n}</span>' if n else ""


def page(title, body, session=None, nav=""):
    """Page frame. Without a session (home page, error) the content sits in a card in the center."""
    right = ""
    links = ""
    if session:
        right = (f'<div class="user"><div class="avatar">{esc(session["login"][:1])}</div>'
                 f'<span class="muted">{esc(session["login"])}</span>'
                 f'<form method="post" action="/admin/logout"><input type="hidden" name="csrf" value="{esc(session["csrf"])}">'
                 '<button class="ghost">Log out</button></form></div>')
        links = '<nav class="nav">' + "".join(
            f'<a href="{h}"{" class=on" if nav == k else ""}>{icon(i)}{t}</a>'
            for k, h, t, i in (("list", "/admin", "Overview", "grid"),
                               ("done", "/admin?ansicht=entschieden", "Decided", "check"),
                               ("catalog", "/admin/katalog", "Catalog", "grid"),
                               ("suggest", "/admin/vorschlaege", "Suggestions" + suggest_badge(), "check"),
                               ("reports", "/admin/meldungen", "Reports" + report_badge(), "flag"),
                               ("displays", "/admin/displays", "Displays", "grid"),
                               ("terms", "/admin/begriffe", "Terms", "globe"))) + "</nav>"
        content = f"<main>{body}</main>"
    else:
        content = f'<div class="hello"><div class="box"><img src="/static/icon.png" alt="">{body}</div></div>'
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{esc(title)} · Display Engine</title>'
            f'<link rel="icon" href="/static/icon.png"><style>{CSS}</style><script src="/static/admin.js" defer></script></head><body>'
            f'<header class="top"><a class="brand" href="/admin"><img src="/static/icon.png" alt="">Display Engine '
            f'<span>Theme Check</span></a>{links}{right}</header>{content}</body></html>')


def theme_texts(theme):
    """All texts that a theme displays or describes (for checking for offensive content)."""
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
    """Answers for display: known colors in English."""
    vals = detail_values(v)
    names = COLOR_DE if k in ("color", "accent") else ruleslib.LANG_NAMES if k == "language" else {}
    return ", ".join(names.get(x, x) for x in vals)


def edit_box(sub, sid, c, action=""):
    """Form "Edit details" on the review page. All questions are in the form;
    the selected category shows the matching ones (admin.js). Answers and keywords are selected
    as in the app from a list (with number of themes and likes) or created anew."""
    entries = published_entries()
    chosen = cats_of(sub)
    # Multiple categories: checkboxes to tick (none = automatic).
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
    return ('<div class="box"><h3>Edit details</h3>'
            f'<form class="stack edit" method="post" action="{action or f"/admin/s/{sid}/edit"}">{c}'
            f'<script type="application/json" id="answers">{data}</script>'
            '<label class="small muted">Title</label>'
            f'<input type="text" name="title" maxlength="80" required value="{esc(sub["title"])}">'
            '<label class="small muted">Categories (multiple allowed, none = automatic)</label>'
            f'<div class="cats" data-cat="1" data-q="{esc(json.dumps(QUESTIONS))}">{opts}</div>'
            + fields +
            '<div class="tagf" data-key="tags" data-max="12"><label class="small muted">Keywords</label>'
            f'<input type="text" class="tagval" name="tags" maxlength="400" value="{esc(", ".join(sub.get("tags", [])))}"></div>'
            '<label class="small muted">Description</label>'
            f'<textarea name="description" rows="3" maxlength="1000">{esc(sub.get("description", ""))}</textarea>'
            '<p class="ferr" hidden></p>'
            + ('<p class="muted small" style="margin:0">The theme is already published: saving changes '
               'its entry in the catalog (meta/), which is then rebuilt automatically.</p>'
               '<button class="ok wide save">Save and update in catalog</button>' if sub["status"] == "approved"
               else '<button class="wide save">Save</button>') + '</form></div>')


REJECT_HINTS = ["Fremde Bilder oder Videos ohne Erlaubnis", "Vorschau passt nicht zum Theme",
                "Funktioniert nicht richtig", "Gibt es schon", "Anstößiger Inhalt"]


def decide_dialogs(sub, sid, c):
    """The second dialogs for approve, reject (reason required) and block (reason and duration)."""
    who = f'<b>{esc(sub["login"])}</b>'
    name = f'<b>„{esc(sub["title"])}“</b>'
    ok = (f'<dialog id="dlg-ok" class="dlg"><form method="post" action="/admin/s/{sid}/approve">{c}'
          '<h3>Approve theme?</h3>'
          f'<div class="dprev"><img src="/admin/s/{sid}/file?name=preview.png" alt=""></div>'
          f'<p>{name} by {who} will be published and then appears for everyone in “Discover”.</p>'
          '<p class="muted small">Preview, files and texts should have been reviewed beforehand: nothing '
          'offensive, no third-party content without permission.</p>'
          '<div class="dbtn"><button type="button" class="ghost" data-close>Cancel</button>'
          '<button class="ok">Approve</button></div></form></dialog>')
    hints = "".join(f'<button type="button" data-fill="{esc(h)}">{esc(h)}</button>' for h in REJECT_HINTS)
    no = (f'<dialog id="dlg-no" class="dlg"><form method="post" action="/admin/s/{sid}/reject">{c}'
          '<h3>Reject theme</h3>'
          f'<p>{name} by {who} will not be published. The submitter sees the reason in Display Engine.</p>'
          f'<label class="small muted">Reason *</label><div class="fills">{hints}</div>'
          '<textarea name="reason" rows="3" required minlength="3" maxlength="300" '
          'placeholder="Why is the theme rejected?"></textarea>'
          '<div class="dbtn"><button type="button" class="ghost" data-close>Cancel</button>'
          '<button class="bad">Reject</button></div></form></dialog>')
    durs = "".join(f'<label><input type="radio" name="dauer" value="{k}"{" checked" if k == "7d" else ""} required>'
                   f'<span>{esc(t)}</span></label>' for k, t, _ in BAN_TIMES)
    ban = (f'<dialog id="dlg-ban" class="dlg"><form method="post" action="/admin/s/{sid}/ban">{c}'
           f'<h3>{esc(sub["login"])} block</h3>'
           f'<p>Rejects {name} and all other pending themes from {who}. During the block, the '
           'account cannot submit, rate or report.</p>'
           f'<label class="small muted">Duration</label><div class="durs">{durs}</div>'
           '<label class="small muted">Reason *</label>'
           '<textarea name="reason" rows="2" required minlength="3" maxlength="300" '
           'placeholder="Shown on the theme and in the block list"></textarea>'
           '<div class="dbtn"><button type="button" class="ghost" data-close>Cancel</button>'
           '<button class="bad">Reject and block</button></div></form></dialog>')
    return ok + no + ban


def apply_edit(sub, f):
    """Transfer the fields from "Edit details" into the submission."""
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
    """Submissions per week (by receipt), stacked by result. SVG without script; numbers
    are in the tooltip and in the table below. Colors: approved, pending, rejected."""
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
    out = [f'<svg class="wchart" viewBox="0 0 {w} {h}" role="img" aria-label="Submissions per week">']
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
               + f" – {sum(r)} total")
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
        # Every second week, counted from "this week", so nothing overlaps.
        if (weeks - 1 - i) % 2 == 0:
            last = i == weeks - 1
            g.append(f'<text class="ax" x="{x + (bar if last else bar / 2):.1f}" y="{h - 6}" '
                     f'text-anchor="{"end" if last else "middle"}">'
                     f'{"this week" if i == weeks - 1 else f"KW {kw}"}</text>')
        out.append("".join(g) + "</g>")
        table += (f"<tr><td>CW {kw} <span class='muted small'>{d0:%d.%m.}–{d1:%d.%m.}</span></td>"
                  + "".join(f"<td>{n}</td>" for n in r) + f"<td><b>{sum(r)}</b></td></tr>")
    out.append("</svg>")
    legend = ('<div class="legend">' + "".join(f'<span><i style="background:{c}"></i>{lab}</span>' for _, lab, c in series)
              + f'<span class="muted small">{sum(map(sum, rows))} Submissions in {weeks} weeks</span></div>')
    tab = ('<details class="tview"><summary>As table</summary><table class="list"><tr><th>Week</th>'
           + "".join(f"<th>{lab}</th>" for _, lab, _ in series) + "<th>Summe</th></tr>" + table + "</table></details>")
    return '<div class="box chart">' + legend + "".join(out) + tab + "</div>"


def fork_html(f):
    """"Fork of" in the dashboard: title (with link, if shared) and author."""
    t = esc(f.get("title", "")) or "<span class='muted'>?</span>"
    if f.get("id"):
        t = f"<a href='{esc(meta_link(f['id']))}' rel='noreferrer' target='_blank'>{t}</a>"
    else:
        t += " <span class='muted'>(not in Discover)</span>"
    return t + (f" · {esc(f['author'])}" if f.get("author") else "")


def sub_card(s, news=(), dups=()):
    ai = AI_REPORTS.get("s-" + s["id"], s.get("sha256"))
    chips = [esc(s["license"]), size_text(s.get("size", 0))]
    if s.get("ported_from"):
        chips.insert(0, "Ported")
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
    """Title without size information at the end: "Night Owl (800x480)" → "Night Owl"."""
    words = str(title).split()
    while len(words) > 1:
        w = words[-1].lower().strip("()[]_-–·/|")
        if not (w == "" or w in SIZE_WORDS or re.fullmatch(r"\d+[x×]\d+", w)):
            break
        words.pop()
    return " ".join(words)


def albums(subs):
    """Submissions by album: same name from the same account (and same author), as in
    "Discover". Order of first submission, largest version first."""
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
    """One card for all versions; leads to the album page."""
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
    """One-time correction: An upload script reported its own themes as "fan art" of "Unknown"
    They have not been converted."""
    for x in store.all():
        if x["status"] == "pending" and x.get("ported_from") == "Fan art, own theme layout" \
                and x.get("original_author") == "Unknown":
            x.update(ported_from="", original_author="")
            store.save(x)


def drop_size_suffixes(store):
    """Pending submissions exempt from the size add-ons in the name."""
    for x in store.all():
        title = x.get("title", "")
        # Different motif than the album "Gabimaru – Flames": own name, otherwise both would merge.
        new = "Gabimaru – Hell's Fire" if title == "Gabimaru – Flames (1920x462)" else album_name(title)
        if x["status"] == "pending" and new != title:
            x["title"] = new
            store.save(x)


def add_languages(store):
    """Pending submissions without language information are given from their fixed texts."""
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

    # ---------- Help
    def log_message(self, fmt, *args):
        pass

    def client_ip(self):
        if CFG.trust_proxy:
            fwd = self.headers.get("X-Forwarded-For", "")
            if fwd:
                # The last entry comes from your own proxy; everything before it anyone can send
                # along themselves.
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
        """Discard the upload without keeping it in memory: Someone rejected mid-send
        would otherwise see no reason."""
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
            # Anyone removed from ADMINS is also dropped from running sessions.
            if s and s["expires"] > time.time() and s["login"].lower() in CFG.admins:
                return s
        return None

    # ---------- Distribution
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        # Anyone logged in to the panel loads many thumbnails per page: no quantity limit.
        if not self.session() and not self.path.startswith("/api/worker/") and not API_RATE.ok(self.client_ip()):
            return self.error(429, "rate")
        u = urllib.parse.urlsplit(self.path)
        p, q = u.path, urllib.parse.parse_qs(u.query)
        if p == "/":
            return self.html(200, page("Theme check", '<h1>Display Engine</h1><p>Custom themes for '
                                       '„Entdecken“ an und werden von Hand geprüft, bevor sie öffentlich werden.</p>'
                                       '<a class="btn" href="/admin">To dashboard</a><p class="muted small">'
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
        self.send(404, "Not found")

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
                return self.send(403, "Session expired – please log in again.")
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
                log("Display responses discarded:", f.get("model", "")[:60], "by", s["login"])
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
        self.send(404, "Not found")

    # ---------- Check worker: fetch themes, submit reports, nothing else
    def worker_ok(self):
        """Checks the key in constant time. Failed attempts are limited per IP."""
        if not CFG.worker_key:
            self.send(404, "Not found")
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
        self.send(404, "Not found")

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

    # ---------- API for the display engine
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
        """Numbers for everyone; with a valid login, add your own votes."""
        out = {"votes": VOTES.all(), "stats": STATS.all()}
        token = self.bearer()
        if token:
            try:
                user = USERS.get(token)
            except GitHubDown:
                # Show the numbers anyway; own votes are missing this time. The app stays logged in.
                out["github_down"] = True
                self.json(200, out)
                return
            if not user:
                return self.error(401, "auth")
            out["login"] = user["login"]
            out["mine"] = VOTES.mine(user["id"])
        self.json(200, out)

    def api_stats(self):
        """{"theme": identifier, "event": "download" | "fav" | "unfav", "client": 32 hex characters}."""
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
        """{"theme": identifier, "vote": 1 | -1 | 0}. Only logged in, not blocked, account old enough."""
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
        """{"theme": identifier, "reason": reason key, "text": free text}. Login is optional;
        one open report per IP and theme."""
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
        log("Report:", tid, reason, user["login"] if user else "anonym")
        n = sum(r["theme"] == tid for r in open_) + 1
        title = next((x["title"] for x in STORE.all() if x.get("theme_id") == tid), tid)
        discord(CFG.discord_reports, f"Report: {title}", text,
                [("Reason", REPORT_REASONS[reason], True), ("Von", user["login"] if user else "anonym", True),
                 ("Open reports", str(n), True)],
                raw_url(f"previews/{tid}.png"), (CFG.public_url + "/admin/meldungen") if CFG.public_url else "",
                0xDA373C)
        self.json(201, {"ok": True})

    def api_display(self):
        """{"model": identifier, "ok": bool, plus DISPLAY_FIELDS}. Without login."""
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
        log("Display:", model, "geht" if ok else "doesn't work")
        discord(CFG.discord_reports, f"Display {'geht' if ok else 'geht NICHT'}: {fields['vendor']} {fields['name']}",
                "", [("Model", model, True), ("USB", fields["usb"] or "-", True), ("Version", fields["app"] or "-", True)],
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
                f'<tr><td>{"geht" if r["ok"] else "<b>not working</b>"}</td><td>{esc(r["usb"])}</td>'
                f'<td>{esc(r["firmware"] or "-")}</td><td>{esc(r["framebuffer"])}, {esc(r["rotation"])}°</td>'
                f'<td>{esc(r["app"])}, {esc(r["os"])}</td><td>{esc(ago(r["at"]))}</td></tr>'
                for r in reversed(rs))
            cards += (f'<div class="card"><h2>{esc(rs[-1]["vendor"])} {esc(rs[-1]["name"])}</h2>'
                      f'<p class="muted">{esc(model)} · {esc(rs[-1]["family"])} · {yes}× works, {len(rs) - yes}× does not work</p>'
                      '<table><tr><th>Ergebnis</th><th>USB</th><th>Firmware</th><th>Bildspeicher</th>'
                      f'<th>Programm</th><th>Wann</th></tr>{rows}</table>'
                      '<form method="post" action="/admin/displays/verwerfen">'
                      f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
                      f'<input type="hidden" name="model" value="{esc(model)}">'
                      '<button class="ghost">Discard responses</button></form></div>')
        body = "<h1>Displays</h1>" + (cards or '<p class="muted">No responses yet.</p>')
        self.send(200, page("Displays", body, s, "displays"))

    def api_submit(self):
        if not (CFG.client_id and CFG.bot_token):
            return self.error(409, "off")
        if not SUBMIT_RATE.ok(self.client_ip()):
            return self.error(429, "rate")
        # First the account, then the upload: without login nothing lands in storage.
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
        """The actual upload of a logged-in account (at most two simultaneously)."""
        data = self.read_body(CFG.max_upload)
        if data is None:
            return self.error(413, "size", CFG.max_upload // (1024 * 1024))
        if user["login"].lower() not in CFG.admins and account_days(user) < CFG.min_account_days:
            return self.error(403, "young", CFG.min_account_days)
        subs = STORE.all()
        mine = [s for s in subs if s["user_id"] == user["id"]]
        # Anyone allowed into the panel (ADMINS) checks it themselves anyway: no quantity limits.
        if user["login"].lower() not in CFG.admins:
            if sum(s["status"] == "pending" for s in mine) >= CFG.max_pending_user:
                return self.error(429, "pending", CFG.max_pending_user)
            day = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).isoformat()
            if sum(s["created"] > day for s in mine) >= CFG.max_per_day:
                return self.error(429, "daily", CFG.max_per_day)
            if sum(s["status"] == "pending" for s in subs) >= CFG.max_pending_total:
                return self.error(429, "full")

        h = lambda k: urllib.parse.unquote(self.headers.get(k, ""))  # noqa: E731
        # All sizes of an album have the same name; the size is shown next to it, not in the name.
        title = album_name(clean(h("X-DE-Title"), 80))
        desc = clean(h("X-DE-Description"), 1000, lines=True)
        tags = [clean(t, 30) for t in re.split(r"[,;]", h("X-DE-Tags")) if t.strip()][:12]
        details = clean_details(h("X-DE-Details"))
        # Categories as in the app (store.rs, CATEGORIES); empty = the app derives them from the
        # tags. Older apps send only one („X-DE-Category“).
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
            log("rejected (validation):", user["login"], r.errors[:3])
            return self.error(422, "invalid", details=r.errors[:20])
        meta = r.theme.get("meta") or {}
        if not details.get("language"):
            details["language"] = ruleslib.static_language(r.theme)
        canvas = r.theme.get("canvas") or {}
        # Converted? The value in the theme counts; the app sends it along additionally.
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
        discord(CFG.discord_themes, f"New submission: {title}", desc,
                [("From", user["login"], True), ("Category", cats_text(info), True),
                 ("Pending", str(sum(x["status"] == "pending" for x in subs) + 1), True)],
                link=(f"{CFG.public_url}/admin/s/{info['id']}" if CFG.public_url else ""), color=0x5865F2)
        self.json(201, {"id": info["id"], "status": "pending"})

    # ---------- Dashboard
    def static_icon(self):
        try:
            with open(os.path.join(HERE, "static", "icon.png"), "rb") as f:
                data = f.read()
        except OSError:
            return self.send(404, "Not found")
        self.send(200, data, "image/png", {"Cache-Control": "public, max-age=86400"})

    def admin_login(self):
        if not (CFG.client_id and CFG.client_secret and CFG.public_url):
            return self.html(400, page("Not configured", "<p>GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET and "
                                       "PUBLIC_URL must be set.</p>"))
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
        # The login must end in the browser in which it was started.
        mine = re.search(r"(?:^|;\s*)de_state=([A-Za-z0-9_-]+)", self.headers.get("Cookie", ""))
        ok = ok and bool(mine) and secrets.compare_digest(mine.group(1).encode(), state.encode())
        if not ok or not code:
            return self.html(400, page("Error", "<p>Login expired. <a href='/admin/login'>Log in again</a></p>"))
        # Answer errors here with 400, not 5xx: a reverse proxy often replaces 5xx pages with its
        # own, then you can't see the reason.
        def failed(reason):
            log("Dashboard login failed:", reason)
            return self.html(400, page("Error", "<p>GitHub did not confirm the login.</p>"
                                       f"<p class='muted'>Reason: <code>{esc(reason)}</code></p>"
                                       "<p><a href='/admin/login'>Log in again</a></p>"))
        try:
            _, tok = http_json("POST", f"{CFG.github_web}/login/oauth/access_token", form={
                "client_id": CFG.client_id, "client_secret": CFG.client_secret, "code": code,
                "redirect_uri": CFG.public_url + "/admin/callback"})
        except (GitHubError, OSError) as e:
            return failed(f"Token query: {e}")
        tok = tok if isinstance(tok, dict) else {}
        token = tok.get("access_token", "")
        if not token:
            # GitHub answers here with 200 and e.g. error=incorrect_client_credentials,
            # bad_verification_code or redirect_uri_mismatch.
            return failed(str(tok.get("error") or "no access key"))
        try:
            _, u = http_json("GET", CFG.github_api + "/user", token=token)
        except (GitHubError, OSError) as e:
            return failed(f"Account query: {e}")
        if u["login"].lower() not in CFG.admins:
            log("Dashboard denied for", u["login"])
            return self.html(403, page("No access", "<p>This account is not allowed to open the dashboard.</p>"))
        sid = secrets.token_urlsafe(32)
        with SESS_LOCK:
            for k in [k for k, v in SESSIONS.items() if v["expires"] < time.time()]:
                del SESSIONS[k]
            SESSIONS[sid] = {"sid": sid, "login": u["login"], "csrf": secrets.token_urlsafe(24),
                             "expires": time.time() + 12 * 3600}
        log("Dashboard: logged in", u["login"])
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
                f'<div class="stat"><b>{len(pending)}</b><span>awaiting review</span></div>'
                f'<div class="stat ok"><b>{n_ok}</b><span>freigegeben</span></div>'
                f'<div class="stat bad"><b>{n_bad}</b><span>abgelehnt</span></div>'
                f'<div class="stat warn"><b>{len(bans)}</b><span>locked accounts</span></div>'
                f'<a class="stat rep" href="/admin/meldungen"><b>{len(REPORTS.open())}</b><span>open reports</span></a></div>')
        if view != "entschieden":
            body += '<h2>Submissions per week</h2>' + week_chart(subs)
        body += publish_flash(q)
        if view != "entschieden":
            groups = albums(pending)
            body += (f'<h2>Awaiting review <span class="count">{len(pending)}</span>'
                     + (f' <span class="muted small">in {len(groups)} groups</span>' if len(groups) < len(pending) else "")
                     + "</h2>")
            pub = published_cached() if pending else []
            body += ('<div class="grid">' + "".join(
                sub_card(g[0], news_of(g[0], pub), duplicates_of(g[0], subs)) if len(g) == 1 else album_card(g)
                for g in groups)
                     + "</div>") if pending else \
                '<div class="empty"><i>✓</i><b>All reviewed</b>New submissions appear here.</div>'
        full = view == "entschieden"
        done.sort(key=lambda x: x.get("decided_at") or x["created"], reverse=True)
        body += (f'<h2>{"Decided" if full else "Recently decided"} <span class="count">{len(done)}</span></h2>')
        if done:
            body += done_table(done if full else done[:15], full)
            if not full and len(done) > 15:
                body += '<p><a href="/admin?ansicht=entschieden">Show all, search and sort</a></p>'
        else:
            body += '<p class="muted">Nothing yet.</p>'
        if bans:
            c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
            body += (f'<h2 id="sperren">Locked accounts <span class="count">{len(bans)}</span></h2>'
                     '<table class="list"><tr><th>Account</th><th>Reason</th><th>Since</th><th>Until</th><th>By</th><th></th></tr>'
                     + "".join(
                         f'<tr><td>{esc(b["login"])}</td><td class="muted">{esc(b.get("reason", ""))}</td>'
                         f'<td class="muted">{esc(b["at"][:10])}</td>'
                         f'<td>{ban_until(b)}</td><td class="muted">{esc(b.get("by", ""))}</td>'
                         f'<td class="r"><form method="post" action="/admin/entsperren" '
                         f'data-confirm="{esc(b["login"])} unlock? The account can then submit, rate and report again.">'
                         f'{c}<input type="hidden" name="uid" value="{esc(uid)}"><button class="ghost">Unlock</button></form></td></tr>'
                         for uid, b in bans) + "</table>")
        self.html(200, page("Theme check", body, s, "done" if view == "entschieden" else "list"))

    def album_of(self, sid):
        """Waiting submissions from the album of `sid` (empty: they no longer exist)."""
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
        error = '<div class="flash">Please provide a reason for rejection.</div>' if q.get("fehler") else ""
        groups = albums(oldest_pending(STORE.all()))
        stops = [f"/admin/album/{g[0]['id']}" if len(g) > 1 else f"/admin/s/{g[0]['id']}" for g in groups]
        at = next(i for i, g in enumerate(groups) if any(x["id"] == sid for x in g))
        body = (review_bar(stops, at, "Group") + publish_flash(q)
                + f'<h2>{esc(album_name(group[0]["title"]))} '
                f'<span class="count">{album_count(group)}</span></h2>{error}'
                f'<form id="album" class="albumbar" method="post" action="/admin/album/{sid}/approve">{c}'
                f'<button>Release selected</button>'
                f'<input type="text" name="reason" maxlength="300" placeholder="Reason for rejection">'
                f'<button class="ghost" formaction="/admin/album/{sid}/reject">Reject selected</button></form>'
                f'<div class="grid">{cards}</div>')
        self.html(200, page("Review album", body, s, "list"))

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
            # One after the other: simultaneous commits into the repository would interfere with
            # each other.
            threading.Thread(target=lambda: [publish_bg(x["id"], s["login"]) for x in chosen], daemon=True).start()
        # Continue with what comes after this album in the order.
        inside = {x["id"] for x in group}
        last = max((i for i, x in enumerate(queue) if x in inside), default=-1)
        flash = f"?frei={chosen[0]['id']}" if action == "approve" and chosen else ""
        self.redirect(self.review_next(queue[last + 1:], flash))

    def review_next(self, ids, flash=""):
        """Address of the next pending submission from `ids`, otherwise the overview."""
        for x in ids:
            if (STORE.get(x) or {}).get("status") == "pending":
                return f"/admin/s/{x}{flash}"
        return f"/admin{flash}"

    def suggestion_target(self, job, fresh=False):
        """(Theme in the form of a submission, image address, page) for an order or None."""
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
                label = {"tags": "Keywords", "category": "Category"}.get(field, DETAIL_LABELS.get(field, field))
                rows += (f'<label class="check"><input type="checkbox" name="s_{i}" value="1" checked><span>'
                         f'<b>{esc(label)}</b>: <span class="muted">{esc(old or "–")}</span> → {esc(new)}</span></label>')
            if not rows:
                continue
            cards.append(f'<form class="rcard" method="post" action="/admin/vorschlag">{c}'
                         f'<input type="hidden" name="job" value="{esc(job)}">'
                         f'<a class="tmb big" href="{link}"><img loading="lazy" src="{esc(img)}" alt=""></a>'
                         f'<div class="rmain"><div class="rhead"><b>{esc(sub.get("title", ""))}</b></div>{rows}'
                         '<div class="racts"><button class="ok" name="act" value="take">Accept</button>'
                         '<button class="ghost" name="act" value="drop">Ignore</button></div></div></form>')
        chat = ""
        for job, asked in AI_REPORTS.questions().items():
            target = self.suggestion_target(job)
            if not target:
                continue
            sub, img, link = target
            for i, q in enumerate(asked):
                buttons = "".join(f'<button class="ghost" name="option" value="{esc(o)}">{esc(o)}</button>'
                                  for o in q["options"])
                label = {"tags": "Keywords", "category": "Category"}.get(q["field"],
                                                                             DETAIL_LABELS.get(q["field"], q["field"]))
                chat += (f'<form class="chat" method="post" action="/admin/antwort">{c}'
                         f'<input type="hidden" name="job" value="{esc(job)}"><input type="hidden" name="i" value="{i}">'
                         f'<a class="tmb" href="{link}"><img loading="lazy" src="{esc(img)}" alt=""></a>'
                         f'<div class="bubble"><small class="muted">{esc(sub.get("title", ""))} · {esc(label)}</small>'
                         f'<p>{esc(q["text"])}</p><div class="answers">{buttons}</div>'
                         '<div class="answers"><input name="text" maxlength="60" placeholder="Own answer …">'
                         '<button class="ok">Send</button>'
                         '<button class="ghost" name="skip" value="1">Any</button></div></div></form>')
        if chat:
            chat = '<h2>Worker Questions</h2><p class="muted">Your answer will appear in the theme afterwards.</p>' + chat
        body = (chat + '<h2>Worker Suggestions</h2><p class="muted">Hooked changes are applied. '
                'A keyword that no longer has a theme will disappear from the filters automatically.</p>'
                + ("".join(cards) or '<div class="empty"><i>✓</i><b>Nothing open</b></div>'))
        self.html(200, page("Suggestions", body, s, "suggest"))

    def admin_answer(self, s, f):
        """Answer to a query: It goes into the queried field, the question disappears."""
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
            # Keywords are added; everything else is replaced.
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
                    log("Answer not saved:", job, e)
                    return self.html(409, page("Error", f"<p>Change in catalog failed: {esc(e)}</p>"
                                                         "<p><a href='/admin/vorschlaege'>Back</a></p>", s))
            else:
                STORE.save(sub)
            log("Query answered:", job, field, "von", s["login"])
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
                        log("Suggestion not saved:", job, e)
                        return self.html(409, page("Error", f"<p>Change in catalog failed: {esc(e)}</p>"
                                                             "<p><a href='/admin/vorschlaege'>Back</a></p>", s))
                else:
                    STORE.save(sub)
                log("Suggestion applied:", job, "von", s["login"])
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
        body = f'<h2>Open Reports <span class="count">{len(open_)}</span></h2>'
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
                     f'<span class="muted small">by {esc(by or "?")}</span><span class="count">{len(rs)} '
                     f'{"Report" if len(rs) == 1 else "Reports"}</span></div><ul class="rlist">{items}</ul>'
                     f'<div class="racts"><a class="small" href="{esc(meta_link(tid))}" target="_blank" rel="noreferrer">In repository</a>'
                     + (f'<a class="small" href="/admin/s/{sub["id"]}">Einreichung</a>' if sub else "")
                     + f'<form method="post" action="/admin/meldungen/erledigt">{c}<input type="hidden" name="theme" value="{esc(tid)}">'
                     '<button class="ghost">Done, theme stays</button></form>'
                     f'<button type="button" class="bad" data-dlg="rm-{esc(tid)}">Remove theme …</button></div></div>'
                     f'<dialog id="rm-{esc(tid)}" class="dlg"><form method="post" action="/admin/meldungen/entfernen">{c}'
                     f'<input type="hidden" name="theme" value="{esc(tid)}"><h3>Remove theme?</h3>'
                     f'<p>{name} will be deleted from the repository (file, preview, entry) and disappears from “Discover” after the '
                     'next catalog build. Anyone who already loaded it keeps it.</p>'
                     '<label class="small muted">Reason *</label><textarea name="reason" rows="2" required minlength="3" '
                     f'maxlength="300">{esc(REPORT_REASONS.get(rs[0]["reason"], ""))}</textarea>'
                     '<div class="dbtn"><button type="button" class="ghost" data-close>Cancel</button>'
                     '<button class="bad">Remove</button></div></form></dialog></div>')
        done = [r for r in reps if r["status"] != "open"]
        body += f'<h2>Done <span class="count">{len(done)}</span></h2>'
        if done:
            body += ('<table class="list"><tr><th>Theme</th><th>Reason</th><th>Text</th><th>By</th><th>Reported</th>'
                     '<th>Ergebnis</th><th>Durch</th></tr>' + "".join(
                         f'<tr><td>{esc(title(r["theme"]))} <span class="id">{esc(r["theme"])}</span></td>'
                         f'<td>{esc(REPORT_REASONS.get(r["reason"], r["reason"]))}</td><td class="muted">{esc(r.get("text", ""))}</td>'
                         f'<td class="muted">{esc(r.get("login") or "anonym")}</td><td class="muted">{esc(r["at"][:10])}</td>'
                         f'<td><span class="pill {"rejected" if r["status"] == "removed" else "approved"}">'
                         f'{"entfernt" if r["status"] == "removed" else "erledigt"}</span></td>'
                         f'<td class="muted">{esc(r.get("handled_by", ""))}</td></tr>' for r in done[:200]) + "</table>")
        else:
            body += '<p class="muted">Nothing yet.</p>'
        self.html(200, page("Reports", body, s, "reports"))

    def catalog_sub(self, tid):
        """A published theme in submission form (for "edit details").
        The details come fresh from meta/, so just-saved data appears immediately."""
        entry = next((e for e in published_entries() if e.get("id") == tid), None)
        if not entry or not THEME_ID.match(tid):
            return None
        if CFG.bot_token:
            try:
                _, cur = http_json("GET", f"{CFG.github_api}/repos/{CFG.repo}/contents/meta/{tid}.json"
                                          f"?ref={CFG.branch}", token=CFG.bot_token)
                entry = dict(entry, **json.loads(base64.b64decode(cur["content"]).decode("utf-8")))
            except (GitHubError, OSError, KeyError, ValueError) as e:
                log("meta not readable:", tid, e)
        return {"theme_id": tid, "status": "approved", "title": entry.get("title", ""),
                "description": entry.get("description", ""), "tags": entry.get("tags", []),
                "category": entry.get("category", ""), "categories": entry.get("categories", []),
                "details": entry.get("details", {}), "preview": entry.get("preview", "")}

    def admin_theme(self, s, tid, q):
        sub = self.catalog_sub(tid)
        if not sub:
            return self.send(404, "Not found")
        c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
        note = ('<div class="callout new">Saved. The catalog rebuilds in a minute or two.</div>'
                if "gespeichert" in q else "")
        body = (f'<a class="back" href="/admin/katalog">← Catalog</a><div class="titlebar"><h1>{esc(sub["title"])}</h1></div>'
                f'{note}<div class="layout"><div><div class="hero"><img src="{esc(raw_url(sub["preview"]))}" alt="Preview">'
                f'</div></div><aside class="side">{edit_box(sub, "", c, f"/admin/theme/{tid}/edit")}</aside></div>')
        self.html(200, page(sub["title"], body, s, "catalog"))

    def admin_theme_edit(self, s, tid, f):
        sub = self.catalog_sub(tid)
        if not sub:
            return self.send(404, "Not found")
        apply_edit(sub, f)
        try:
            update_meta(sub, s["login"])
        except (GitHubError, OSError, KeyError, ValueError) as e:
            log("Catalog change failed:", tid, e)
            return self.html(409, page("Error", f"<p>Change in catalog failed: {esc(e)}</p>"
                                                 f"<p><a href='/admin/theme/{esc(tid)}'>Back</a></p>", s))
        log("Details changed:", tid, "von", s["login"])
        self.redirect(f"/admin/theme/{tid}?gespeichert=1")

    def admin_catalog(self, s):
        """Fixed rules for all published themes. Nothing is changed here."""
        entries = [e for e in published_entries() if THEME_ID.match(e.get("id", ""))]
        twins = ruleslib.same_titles(entries)
        rows, missing, n = [], 0, {"rejected": 0, "warn": 0, "approved": 0}
        for e in entries:
            tid = e["id"]
            found = catalog_findings(e)
            if found is None:
                missing += 1
                continue
            # Text in the image: when it was released, someone had already seen it.
            found = [f for f in found if f["code"] != "words"]
            ai = AI_REPORTS.get("p-" + tid, e.get("sha256"))
            if ai:
                found = found + [dict(f, text="KI: " + f["text"]) for f in ai["findings"]]
            if tid in twins:
                found = found + [ruleslib.finding(ruleslib.UNSURE, "title", f"Same title as {', '.join(twins[tid])}")]
            n[verdict(found)[0]] += 1
            rows.append((e, found))
        rows.sort(key=lambda r: (verdict(r[1])[0] != "rejected", -len(r[1]), str(r[0].get("title", "")).lower()))
        body = ('<div class="stats">'
                f'<div class="stat bad"><b>{n["rejected"]}</b><span>with issue</span></div>'
                f'<div class="stat warn"><b>{n["warn"]}</b><span>with warning</span></div>'
                f'<div class="stat ok"><b>{n["approved"]}</b><span>passt</span></div></div>'
                '<p class="muted">Fixed rules for all published themes. Nothing here is changed automatically '
                'or removed.</p>')
        if missing:
            body += f'<p class="muted">{missing} Themes are still loading and will appear shortly.</p>'
        if rows:
            body += '<table class="list"><tr><th></th><th>Theme</th><th>Findings</th></tr>' + "".join(
                f'<tr><td><img loading="lazy" width="110" src="{esc(raw_url(e.get("preview") or ""))}" alt=""></td>'
                f'<td><b>{esc(e.get("title", ""))}</b> <span class="muted">{esc(e.get("width"))} × {esc(e.get("height"))}</span><br><code>{esc(e["id"])}</code><br>{verdict_pill(f)}'
                + f'<br><a class="small" href="/admin/theme/{esc(e["id"])}">Edit details</a>'
                + f'</td><td>{findings_list(f)}</td></tr>' for e, f in rows) + "</table>"
        self.html(200, page("Catalog", body, s, "catalog"))

    def admin_terms(self, s, q, problems=()):
        groups = terms_groups()
        loose = unassigned_answers(published_cached(), groups)
        c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
        opts = '<option value="">New group</option>' + "".join(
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
                    if gid else "<b>Create new group</b>")
            dele = (f'<button type="submit" class="bad" formaction="/admin/begriffe/loeschen">Delete group</button>'
                    if gid else "")
            return (f'<details class="tgrp"{" open" if open_ else ""}><summary>{head}</summary>'
                    f'<form method="post" action="/admin/begriffe/speichern">{c}<input type="hidden" name="id" value="{esc(gid)}">'
                    f'<div class="tnames">{fields}</div>'
                    '<label class="small muted">Other spellings (comma or new line; also mixed German-English, typo variants)</label>'
                    f'<textarea name="aliases" rows="2" maxlength="2400">{esc(", ".join(g.get("aliases", [])))}</textarea>'
                    f'<div class="dbtn">{dele}<button>Speichern</button></div></form></details>')

        body = ('<h2>Terms</h2><p class="muted">Same thing in several languages and spellings '
                '(„Dunkelblau“, „dark blue“, „navy“). In „Entdecken“ findet die Suche dann jede davon, '
                'Filter zählen sie zusammen und angezeigt wird der Name in der Sprache des Nutzers '
                '(otherwise English, otherwise as typed). What users enter remains unchanged; proper names '
                '(Games, figures) usually need no group. Changes appear after the next '
                'catalog build (a few minutes).</p>')
        if problems:
            body += '<div class="err">' + "<br>".join(esc(x) for x in problems) + "</div>"
        body += f'<h2>Without group <span class="count">{len(loose)}</span></h2>'
        if loose:
            body += ('<table class="list"><tr><th>Answer / keyword</th><th>Question</th><th>Themes</th><th>Assign</th></tr>'
                     + "".join(
                         f'<tr><td>{esc(x)}</td><td class="muted">'
                         f'{esc(", ".join(DETAIL_LABELS.get(k, "Keyword") for k in sorted(keys)))}</td><td>{n}</td>'
                         f'<td><form method="post" action="/admin/begriffe/zuordnen" class="tassign">{c}'
                         f'<input type="hidden" name="value" value="{esc(x)}"><select name="group">{opts}</select>'
                         '<button class="ghost">Assign</button></form></td></tr>' for x, n, keys in loose[:300])
                     + "</table>")
        else:
            body += '<p class="muted">All assigned.</p>'
        body += f'<h2>Groups <span class="count">{len(groups)}</span></h2>'
        body += group_form({}, open_=not groups)
        focus = (q.get("g") or [""])[0]
        body += "".join(group_form(g, g["id"] == focus) for g in sorted(groups, key=lambda g: group_title(g).lower()))
        self.html(200, page("Terms", body, s, "terms"))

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
                    what = f"new group {gid}"
            elif action == "loeschen":
                groups = [g for g in groups if g["id"] != gid]
                what = f"{gid} deleted"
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
                what = f"{gid} saved"
            try:
                problems = save_terms(groups, f"Terms: {what} ({s['login']})")
            except (GitHubError, OSError) as e:
                problems = [f"Saving failed: {e}"]
        if problems:
            return self.admin_terms(s, {"g": [gid]}, problems)
        log("Terms:", what, "von", s["login"])
        self.redirect(f"/admin/begriffe?g={urllib.parse.quote(gid)}" if gid else "/admin/begriffe")

    def admin_report_action(self, s, action, f):
        tid = f.get("theme", "")
        if not THEME_ID.match(tid):
            return self.redirect("/admin/meldungen")
        if action == "erledigt":
            n = REPORTS.close_theme(tid, s["login"], "done")
            log("Messages resolved:", tid, n, "von", s["login"])
            return self.redirect("/admin/meldungen")
        reason = clean(f.get("reason", ""), 300)
        if not reason:
            return self.redirect("/admin/meldungen")
        try:
            remove_theme(tid, s["login"], reason)
        except (GitHubError, OSError, KeyError, ValueError) as e:
            log("Removal failed:", tid, e)
            return self.html(409, page("Error", f"<p>Removal failed: {esc(e)}</p>"
                                                 "<p><a href='/admin/meldungen'>Back</a></p>", s))
        for x in STORE.all():
            if x.get("theme_id") == tid:
                x.update(status="removed", reason=f"Removed: {reason}", decided_by=s["login"], decided_at=now_iso())
                STORE.save(x)
        n = REPORTS.close_theme(tid, s["login"], "removed", reason)
        log("Theme removed:", tid, "von", s["login"], f"({n} messages)")
        discord(CFG.discord_reports, f"Theme removed: {tid}", reason, [("By", s["login"], True)], color=0x4E5058)
        self.redirect("/admin/meldungen")

    def admin_detail(self, s, sid, q=None):
        sub = STORE.get(sid)
        if not sub:
            return self.send(404, "Not found")
        rows = [("Von", f"<a href='https://github.com/{esc(sub['login'])}' rel='noreferrer' target='_blank'>{esc(sub['login'])}</a>"),
                ("Submitted", f"{esc(sub['created'][:16].replace('T', ' '))} <span class='muted'>({ago(sub['created'])})</span>"),
                ("Display", f"{esc(sub.get('display') or 'beliebig')} · {sub.get('width')}×{sub.get('height')}"),
                ("License", esc(sub["license"])), ("Size", size_text(sub["size"])),
                *([("Converted from", esc(sub["ported_from"])),
                   ("Original by", esc(sub.get("original_author", "")))] if sub.get("ported_from") else []),
                *([("Fork of", fork_html(sub["fork_of"]))] if sub.get("fork_of") else []),
                ("Keywords", esc(", ".join(sub.get("tags", []))) or "<span class='muted'>–</span>"),
                ("Category", esc(cats_text(sub, "")) or "<span class='muted'>automatic</span>"),
                *[(esc(DETAIL_LABELS.get(k, k)), esc(show_values(k, v))) for k, v in sub.get("details", {}).items()],
                ("SHA-256", f"<code>{esc(sub['sha256'][:16])}…</code>")]
        if sub.get("theme_id"):
            rows.append(("Identifier", f"<code>{esc(sub['theme_id'])}</code>"))
            d, fav = STATS.get(sub["theme_id"]) if STATS else (0, 0)
            up, down = (VOTES.counts(sub["theme_id"])[:2]) if VOTES else (0, 0)
            rows.append(("Numbers", f"{d} Downloads · {fav} Favorites · {up} Likes · {down} Dislikes"))
        side = ('<div class="box"><h3>Details</h3><dl>'
                + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl></div>")
        side += ("<div class='box'><h3>Description</h3><p class='desc'>"
                 + (esc(sub["description"]) or "<span class='muted'>No description.</span>") + "</p></div>")
        if sub.get("ported_from"):
            side += ("<div class='callout'>Umgewandeltes Theme. Bitte prüfen, ob „"
                     + esc(sub.get("original_author", "")) + "“ das Teilen erlaubt (z. B. eigenes Werk, "
                     "free license of the original). Images and videos from games, anime or films "
                     "usually do not belong to the theme author.</div>")
        side += "".join(f"<div class='callout'>{esc(n)}</div>" for n in sub.get("notes", []))
        if sub["status"] == "pending":
            found = rule_findings(STORE.theme_path(sid), sub)
            if found is not None:
                side += (f'<div class="box"><h3>Automatic check</h3><p style="margin:0 0 8px">{verdict_pill(found)}</p>'
                         + findings_list(found)
                         + '<p class="muted small" style="margin:8px 0 0">Fixed rules, no AI. Text and logos embedded in the '
                           'image are not detected. You must decide.</p></div>')
            side += ai_box("s-" + sid, sub.get("sha256"))
            dups = duplicates_of(sub, STORE.all())
            if dups:
                side += ("<div class='callout dup'><b>Duplicate.</b> This exact theme already exists "
                         "(same content, only name or preview image may differ):<ul>"
                         + "".join(f"<li><a href='{esc(u)}'>{esc(t)}</a></li>" if u else f"<li>{esc(t)}</li>"
                                   for t, u in dups) + "</ul></div>")
            news = news_of(sub, published_cached())
            if news:
                side += ("<div class='callout new'><b>New in catalog.</b> This submission introduces something "
                         "not yet found in any theme. Please check spelling, otherwise duplicate "
                         "doppelte Filter in „Entdecken“.<div class='chips' style='margin-top:6px'>"
                         + news_chips(news) + "</div></div>")
            c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
            side += edit_box(sub, sid, c)
            side += ('<div class="box"><h3>Decision</h3><p class="muted small">Changes above are saved along with it '
                     '</p><div class="acts">'
                     '<button type="button" class="ok wide" data-dlg="dlg-ok">Approve …</button>'
                     '<button type="button" class="bad wide" data-dlg="dlg-no">Reject …</button>'
                     '<button type="button" class="ghost wide" data-dlg="dlg-ban">Reject and block account …</button>'
                     '</div></div>' + decide_dialogs(sub, sid, c))
        else:
            if sub["status"] == "approved" and sub.get("theme_id"):
                side += edit_box(sub, sid, f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">')
            dec = f"{esc(sub.get('decided_by', ''))} · {esc(sub.get('decided_at', '')[:16].replace('T', ' '))}"
            side += (f"<div class='box'><h3>Decision</h3><p style='margin:0'>"
                     f"<span class='pill {sub['status']}'>{status_text(sub['status'])}</span> <span class='muted'>{dec}</span></p>"
                     + (f"<p class='desc' style='margin-top:8px'>{esc(sub['reason'])}</p>" if sub.get("reason") else "")
                     + "</div>")
        main = ""
        path = STORE.theme_path(sid)
        if os.path.exists(path):
            main += (f'<div class="hero"><img src="/admin/s/{sid}/file?name=preview.png" alt="Preview"></div>'
                     '<p class="hint">The preview image is created by the submitter. Therefore also check every file '
                     'below.</p>')
            with open(path, "rb") as f:
                data = f.read()
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                theme = json.loads(z.read("theme.json").decode("utf-8-sig"))
                assets = [i for i in z.infolist() if i.filename.startswith("assets/") and not i.is_dir()]
            main += f'<h2>Files <span class="count">{len(assets)}</span></h2>'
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
                main += '<p class="muted">No images, videos, sounds or fonts.</p>'
            texts = theme_texts(theme)
            main += f'<h2>Texts in theme <span class="count">{len(texts)}</span></h2>'
            main += ('<div class="box"><ul class="texts">' + "".join(
                f"<li><code>{esc(w)}</code>{esc(t)}</li>" for w, t in texts) + "</ul></div>") if texts else \
                '<p class="muted">None.</p>'
            main += (f"<details><summary>Show theme.json</summary>"
                     f"<pre>{esc(json.dumps(theme, indent=2, ensure_ascii=False))}</pre></details>")
        else:
            main += ('<div class="empty"><b>File no longer on server</b>After a decision the '
                     'uploaded file is deleted.' + (f' Approved themes are in the <a href="https://github.com/'
                                                       f'{esc(CFG.repo)}" target="_blank">repository</a>.'
                                                       if sub["status"] == "approved" else "") + '</div>')
        queue = review_queue() if sub["status"] == "pending" else []
        bar = review_bar([f"/admin/s/{x}" for x in queue], queue.index(sid), "Theme") if sid in queue \
            else '<a class="back" href="/admin">← Overview</a>'
        body = (bar + publish_flash(q or {}) + f'<div class="titlebar"><h1>{esc(sub["title"])}</h1>'
                f'<span class="pill {sub["status"]}">{status_text(sub["status"])}</span></div>'
                f'<div class="layout"><div>{main}</div><aside class="side">{side}</aside></div>')
        self.html(200, page(sub["title"], body, s))

    def admin_file(self, sid, name):
        sub = STORE.get(sid)
        path = STORE.theme_path(sid)
        if not sub or not os.path.exists(path) or not (name == "preview.png" or detheme.SAFE_ASSET.match(name)):
            return self.send(404, "Not found")
        ext = name.rsplit(".", 1)[-1].lower()
        ctype = MIME.get(ext)
        if not ctype:
            return self.send(404, "Not found")
        try:
            with zipfile.ZipFile(path) as z:
                data = z.read(name)
        except KeyError:
            return self.send(404, "Not found")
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
        """Change details before release (title, category, keywords, answers)."""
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
                log("Catalog change failed:", sid, e)
                return self.html(409, page("Error", f"<p>Change in catalog failed: {esc(e)}</p>"
                                                     f"<p><a href='/admin/s/{sid}'>Back</a></p>", s))
            theme_post(sub, sub["theme_id"], updated=True)
        STORE.save(sub)
        log("Details changed:", sid, "von", s["login"])
        self.redirect(f"/admin/s/{sid}?gespeichert=1")

    def admin_action(self, s, sid, action, f):
        sub = STORE.get(sid)
        if not sub or sub["status"] != "pending":
            return self.redirect(f"/admin/s/{sid}")
        queue = review_queue()
        at = queue.index(sid) if sid in queue else 0
        # Everything after it first, then the skipped ones before it.
        rest = queue[at + 1:] + queue[:at]
        reason = clean(f.get("reason", ""), 300)
        # The decision sends the details along: unsaved changes are not lost.
        if "title" in f:
            apply_edit(sub, f)
            STORE.save(sub)
        if action == "approve":
            # Return to the overview immediately; GitHub often needs a few seconds.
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
                        other.update(status="rejected", reason="Account locked", decided_by=s["login"], decided_at=now_iso())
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
        """Aborted connections (browser closes, scanner, timeout) are normal
        and are logged without a stack trace; everything else as usual."""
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
            log("Release interrupted (restart), waiting again:", x["id"])
            for k in ("decided_by", "decided_at"):
                x.pop(k, None)
            x["status"] = "pending"
            STORE.save(x)
    if ENV_LOADED:
        log(f"{ENV_LOADED} Settings from {ENV_FILE} read")
    log("Discord:", "Themes " + ("an" if CFG.discord_themes else "aus") + ", messages "
        + ("an" if CFG.discord_reports else "aus"))
    missing = [n for n, v in (("GITHUB_CLIENT_ID", CFG.client_id), ("GITHUB_CLIENT_SECRET", CFG.client_secret),
                              ("GITHUB_BOT_TOKEN", CFG.bot_token), ("PUBLIC_URL", CFG.public_url)) if not v]
    if missing:
        log("Warning, not set:", ", ".join(missing), "– Sharing or dashboard won't work then.")
    try:
        import jsonschema  # noqa: F401,PLC0415
    except ImportError:
        log("Warning: jsonschema missing, theme.json not validated against schema.")
    srv = Server((CFG.host, CFG.port), Handler)
    threading.Thread(target=catalog_loop, daemon=True).start()
    log(f"Display Engine Share {VERSION} stops {CFG.host}:{CFG.port}, repo {CFG.repo}, "
        f"Data in {CFG.data}, {sum(s['status'] == 'pending' for s in STORE.all())} waiting")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
