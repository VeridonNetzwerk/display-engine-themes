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
        self.admins = {a.strip().lower() for a in env("ADMINS", owner).split(",") if a.strip()}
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
LICENSES = ["CC-BY-4.0", "CC-BY-SA-4.0", "CC0-1.0", "MIT", "GPL-3.0-or-later"]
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
    "banned": ("Dein Konto darf keine Themes mehr einreichen.", "Your account may no longer submit themes."),
    "young": ("Dein GitHub-Konto ist jünger als {0} Tage.", "Your GitHub account is younger than {0} days."),
    "pending": ("Du hast schon {0} Themes, die noch geprüft werden. Warte bitte, bis sie angesehen wurden.",
                "You already have {0} themes waiting for review. Please wait until they have been looked at."),
    "daily": ("Heute ist dein Limit von {0} Einreichungen erreicht.", "You reached today's limit of {0} submissions."),
    "full": ("Gerade warten zu viele Themes auf Prüfung. Versuch es später noch einmal.",
             "Too many themes are waiting for review right now. Please try again later."),
    "size": ("Das Theme ist größer als {0} MB.", "The theme is larger than {0} MB."),
    "title": ("Der Name fehlt oder ist zu lang.", "The name is missing or too long."),
    "license": ("Unbekannte Lizenz.", "Unknown license."),
    "invalid": ("Das Theme hat die Prüfung nicht bestanden.", "The theme did not pass the check."),
    "rate": ("Zu viele Anfragen. Versuch es später noch einmal.", "Too many requests. Please try again later."),
    "off": ("Teilen ist auf diesem Server nicht eingerichtet.", "Sharing is not set up on this server."),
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


class UserCache:
    """GitHub-Zugangsschlüssel → Konto, 10 Minuten zwischengespeichert (nur der Hash des Schlüssels)."""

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
        except (GitHubError, OSError):
            return None
        user = {"login": u["login"], "id": u["id"], "created_at": u.get("created_at", "")}
        with self.lock:
            if len(self.items) > 5000:
                self.items.clear()
            self.items[key] = (time.time() + 600, user)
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


# ----------------------------------------------------------------------------------- Freigabe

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
        "file": f"themes/{tid}.detheme",
        "preview": f"previews/{tid}.png",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "license": sub["license"],
        "added": datetime.date.today().isoformat(),
        "submitted_by": sub["login"],
        "submission": sub["id"],
    }
    files = [
        (entry["file"], data),
        (entry["preview"], preview),
        (f"meta/{tid}.json", (json.dumps(entry, indent=2, ensure_ascii=False) + "\n").encode()),
    ]
    blobs = []
    for path, content in files:
        _, b = http_json("POST", f"{api}/git/blobs", token=tok, timeout=300,
                         body={"content": base64.b64encode(content).decode(), "encoding": "base64"})
        blobs.append({"path": path, "mode": "100644", "type": "blob", "sha": b["sha"]})
    msg = f"Theme {tid} von {sub['login']} (freigegeben von {by})"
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
            return tid
        except GitHubError as e:
            if e.status != 422:
                raise
            time.sleep(1)
    raise GitHubError(409, "main hat sich mehrfach gleichzeitig geändert")


# --------------------------------------------------------------------------------- Dashboard

CSS = """
*{box-sizing:border-box}body{margin:0;background:#313338;color:#f2f3f5;font:14px/1.45 "Segoe UI",system-ui,sans-serif}
a{color:#949cf7}header{background:#1e1f22;padding:12px 20px;display:flex;gap:16px;align-items:center}
header b{font-size:16px}header form{margin-left:auto}main{padding:20px;max-width:1300px;margin:auto}
h2{font-size:15px;color:#949cf7;letter-spacing:.04em;text-transform:uppercase;margin:24px 0 10px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}
.card{background:#2b2d31;border-radius:6px;overflow:hidden;border:1px solid #3a3c42}
.card a{text-decoration:none;color:inherit;display:block}.card img{width:100%;height:150px;object-fit:contain;background:#111214;display:block}
.card div{padding:8px 10px}.muted{color:#949ba4;font-size:12px}
.pill{display:inline-block;border-radius:10px;padding:1px 8px;font-size:12px;background:#4e5058}
.pending{background:#5865f2}.approved{background:#23a55a}.rejected{background:#da373c}
.big{width:100%;max-height:420px;object-fit:contain;background:#111214;border-radius:6px}
table{border-collapse:collapse}td{padding:3px 12px 3px 0;vertical-align:top}
.assets{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.assets figure{margin:0;background:#2b2d31;border-radius:6px;padding:8px}
.assets img,.assets video{width:100%;max-height:260px;object-fit:contain;background:#111214}
.assets audio{width:100%}figcaption{font-size:12px;color:#b5bac1;margin-top:4px;word-break:break-all}
.actions{display:flex;gap:10px;flex-wrap:wrap;margin:16px 0}.actions form{display:flex;gap:6px}
button{border:0;border-radius:4px;padding:8px 14px;color:#fff;background:#4e5058;font:inherit;cursor:pointer}
button.ok{background:#23a55a}button.bad{background:#da373c}button.acc{background:#5865f2}
input[type=text]{background:#1e1f22;color:#f2f3f5;border:1px solid #3f4147;border-radius:4px;padding:7px;min-width:260px}
pre{background:#1e1f22;padding:10px;border-radius:6px;overflow:auto;max-height:400px;font-size:12px}
.warn{color:#f0b232}.texts li{margin:2px 0}
"""


def esc(s):
    return html.escape(str(s), quote=True)


def page(title, body, session=None):
    top = ""
    if session:
        top = (f'<form method="post" action="/admin/logout"><input type="hidden" name="csrf" value="{esc(session["csrf"])}">'
               f'<span class="muted">{esc(session["login"])}</span> <button>Abmelden</button></form>')
    return (f'<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{esc(title)}</title><style>{CSS}</style></head>'
            f'<body><header><b>Display Engine · Theme-Prüfung</b><a href="/admin">Übersicht</a>{top}</header>'
            f'<main>{body}</main></body></html>')


def theme_texts(theme):
    """Alle Texte, die ein Theme anzeigt oder beschreibt (zum Prüfen auf Anstößiges)."""
    out = []
    meta = theme.get("meta") or {}
    for k in ("name", "author", "license"):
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


def sub_card(s):
    img = f'<img loading="lazy" src="/admin/s/{s["id"]}/file?name=preview.png" alt="">' if s["status"] == "pending" else ""
    return (f'<div class="card"><a href="/admin/s/{s["id"]}">{img}<div><b>{esc(s["title"])}</b><br>'
            f'<span class="muted">{esc(s["login"])} · {esc(s["created"][:16].replace("T", " "))}</span><br>'
            f'<span class="pill {s["status"]}">{status_text(s["status"])}</span></div></a></div>')


def status_text(st):
    return {"pending": "wartet", "approved": "freigegeben", "rejected": "abgelehnt"}.get(st, st)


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
        h = {"Content-Security-Policy": "default-src 'none'; img-src 'self'; media-src 'self'; "
                                        "style-src 'unsafe-inline'; form-action 'self' https://github.com; "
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
            return self.html(200, page("Display Engine", '<p>Hier nimmt <a href="https://github.com/VeridonNetzwerk/display-engine">'
                                       'Display Engine</a> eigene Themes für „Entdecken“ an.</p>'))
        if p == "/api/health":
            return self.json(200, {"ok": True, "version": VERSION})
        if p == "/api/config":
            return self.json(200, {"client_id": CFG.client_id, "max_upload": CFG.max_upload,
                                   "licenses": LICENSES, "repo": CFG.repo,
                                   "enabled": bool(CFG.client_id and CFG.bot_token)})
        if p == "/api/submissions":
            return self.api_mine()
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
            m = re.match(r"^/admin/s/([a-f0-9]{16})(/file)?$", p)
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
        if p.startswith("/admin/"):
            s = self.session()
            f = self.form()
            if not s or not secrets.compare_digest(f.get("csrf", ""), s["csrf"]):
                return self.send(403, "Sitzung abgelaufen – bitte neu anmelden.")
            if p == "/admin/logout":
                with SESS_LOCK:
                    SESSIONS.pop(s["sid"], None)
                return self.redirect("/", {"Set-Cookie": "de_admin=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax"})
            m = re.match(r"^/admin/s/([a-f0-9]{16})/(approve|reject|ban)$", p)
            if m:
                return self.admin_action(s, m.group(1), m.group(2), f)
        self.send(404, "Nicht gefunden")

    # ---------- API für Display Engine
    def api_user(self):
        user = USERS.get(self.bearer())
        if not user:
            self.error(401, "auth")
        return user

    def api_mine(self):
        user = self.api_user()
        if not user:
            return
        mine = [{"id": s["id"], "title": s["title"], "status": s["status"], "reason": s.get("reason", ""),
                 "created": s["created"], "theme_id": s.get("theme_id", "")}
                for s in STORE.all() if s["user_id"] == user["id"]][:50]
        self.json(200, {"login": user["login"], "submissions": mine})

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
            "license": lic,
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
        done = [x for x in subs if x["status"] != "pending"][:60]
        body = f"<h2>Wartet auf Prüfung ({len(pending)})</h2>"
        body += '<div class="grid">' + "".join(sub_card(x) for x in pending) + "</div>" if pending else \
            '<p class="muted">Nichts zu tun.</p>'
        body += "<h2>Zuletzt entschieden</h2>"
        body += '<div class="grid">' + "".join(sub_card(x) for x in done) + "</div>" if done else \
            '<p class="muted">Noch nichts.</p>'
        if STORE.bans:
            body += "<h2>Gesperrt</h2><ul>" + "".join(
                f"<li>{esc(b['login'])} – {esc(b.get('reason', ''))} <span class='muted'>({esc(b['at'][:10])})</span></li>"
                for b in STORE.bans.values()) + "</ul>"
        self.html(200, page("Theme-Prüfung", body, s))

    def admin_detail(self, s, sid):
        sub = STORE.get(sid)
        if not sub:
            return self.send(404, "Nicht gefunden")
        body = f"<h2>{esc(sub['title'])} <span class='pill {sub['status']}'>{status_text(sub['status'])}</span></h2>"
        rows = [("Eingereicht von", f"<a href='https://github.com/{esc(sub['login'])}' rel='noreferrer'>{esc(sub['login'])}</a>"),
                ("Am", esc(sub["created"].replace("T", " "))),
                ("Für Display", f"{esc(sub.get('display') or 'beliebig')} ({sub.get('width')}×{sub.get('height')})"),
                ("Lizenz", esc(sub["license"])), ("Größe", f"{sub['size'] // 1024} KB"),
                ("Stichwörter", esc(", ".join(sub.get("tags", [])))),
                ("SHA-256", f"<code>{esc(sub['sha256'])}</code>")]
        if sub.get("reason"):
            rows.append(("Grund", esc(sub["reason"])))
        if sub.get("theme_id"):
            rows.append(("In der Sammlung", f"<code>{esc(sub['theme_id'])}</code>"))
        if sub.get("decided_by"):
            rows.append(("Entschieden von", esc(f"{sub['decided_by']} am {sub.get('decided_at', '')[:16]}")))
        path = STORE.theme_path(sid)
        has_file = os.path.exists(path)
        if has_file:
            body += f'<img class="big" src="/admin/s/{sid}/file?name=preview.png" alt="Vorschau">'
            body += '<p class="muted">Das Vorschaubild erzeugt der Einsender. Sieh dir deshalb auch jede Datei unten an.</p>'
        body += "<table>" + "".join(f"<tr><td class='muted'>{k}</td><td>{v}</td></tr>" for k, v in rows) + "</table>"
        body += f"<h2>Beschreibung</h2><p style='white-space:pre-wrap'>{esc(sub['description']) or '<span class=muted>–</span>'}</p>"
        for n in sub.get("notes", []):
            body += f"<p class='warn'>{esc(n)}</p>"
        if has_file:
            with open(path, "rb") as f:
                data = f.read()
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                theme = json.loads(z.read("theme.json").decode("utf-8-sig"))
                assets = [i for i in z.infolist() if i.filename.startswith("assets/") and not i.is_dir()]
            texts = theme_texts(theme)
            body += "<h2>Texte im Theme</h2>"
            body += ("<ul class='texts'>" + "".join(f"<li><span class='muted'>{esc(w)}</span> {esc(t)}</li>" for w, t in texts)
                     + "</ul>") if texts else "<p class='muted'>Keine.</p>"
            body += f"<h2>Dateien ({len(assets)})</h2><div class='assets'>"
            for i in assets:
                ext = i.filename.rsplit(".", 1)[-1].lower()
                src = f"/admin/s/{sid}/file?name={urllib.parse.quote(i.filename)}"
                cap = f"<figcaption>{esc(i.filename)} · {i.file_size // 1024} KB</figcaption>"
                if ext in ("png", "jpg", "jpeg", "gif", "webp", "bmp"):
                    media = f'<img loading="lazy" src="{src}" alt="">'
                elif MIME.get(ext, "").startswith("video/"):
                    media = f'<video controls muted preload="metadata" src="{src}"></video>'
                elif MIME.get(ext, "").startswith("audio/"):
                    media = f'<audio controls preload="none" src="{src}"></audio>'
                else:
                    media = '<p class="muted">Schriftart</p>'
                body += f"<figure>{media}{cap}</figure>"
            body += "</div>"
            body += f"<details><summary class='muted'>theme.json</summary><pre>{esc(json.dumps(theme, indent=2, ensure_ascii=False))}</pre></details>"
        if sub["status"] == "pending":
            c = f'<input type="hidden" name="csrf" value="{esc(s["csrf"])}">'
            body += ('<div class="actions">'
                     f'<form method="post" action="/admin/s/{sid}/approve">{c}<button class="ok">Freigeben</button></form>'
                     f'<form method="post" action="/admin/s/{sid}/reject">{c}<input type="text" name="reason" '
                     'placeholder="Grund (sieht der Einsender)" required maxlength="300"><button class="bad">Ablehnen</button></form>'
                     f'<form method="post" action="/admin/s/{sid}/ban">{c}<input type="text" name="reason" '
                     'placeholder="Grund der Sperre" maxlength="300"><button class="bad">Ablehnen und sperren</button></form>'
                     "</div>")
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

    def admin_action(self, s, sid, action, f):
        sub = STORE.get(sid)
        if not sub or sub["status"] != "pending":
            return self.redirect(f"/admin/s/{sid}")
        reason = clean(f.get("reason", ""), 300)
        if action == "approve":
            try:
                with open(STORE.theme_path(sid), "rb") as fh:
                    data = fh.read()
                tid = publish(sub, data, s["login"])
            except (GitHubError, OSError, KeyError) as e:
                log("Freigabe fehlgeschlagen:", sid, e)
                return self.html(409, page("Fehler", f"<p>Freigeben ging nicht: {esc(e)}</p><p><a href='/admin/s/{sid}'>Zurück</a></p>", s))
            sub.update(status="approved", theme_id=tid)
            log("freigegeben:", sid, "als", tid, "von", s["login"])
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


def main():
    global STORE
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    STORE = Store(CFG.data)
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
    srv = ThreadingHTTPServer((CFG.host, CFG.port), Handler)
    srv.daemon_threads = True
    log(f"Display Engine Share {VERSION} hört auf {CFG.host}:{CFG.port}, Repo {CFG.repo}, "
        f"Daten in {CFG.data}, {sum(s['status'] == 'pending' for s in STORE.all())} wartend")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
