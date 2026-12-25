# SPDX-License-Identifier: GPL-3.0-or-later
"""Prüft eine .detheme-Datei (ZIP), ohne etwas zu entpacken oder auszuführen.

Dieselben Grenzen wie in Display Engine (crates/de-theme/src/package.rs), dazu:
- jede Datei muss nach ihrem Inhalt (nicht nur nach der Endung) zu ihrer Art passen,
- ein Vorschaubild (preview.png) ist Pflicht,
- theme.json wird gegen das JSON-Schema geprüft, falls `jsonschema` installiert ist.
"""

import hashlib
import io
import json
import os
import re
import zipfile
import zlib

MAX_FILES = 256
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 96 * 1024 * 1024
MAX_PREVIEW_BYTES = 3 * 1024 * 1024
MAX_ANIM_BYTES = 4 * 1024 * 1024
MAX_RATIO = 200  # entpackt / gepackt, gegen ZIP-Bomben
MAX_CANVAS = 4096

IMAGE = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}
FONT = {"ttf", "otf"}
VIDEO = {"mp4", "m4v", "mov", "wmv", "avi", "mkv"}
AUDIO = {"mp3", "wav", "m4a", "aac", "wma", "flac", "ogg"}
# 3D-Objekte: reine Geometrie, Display Engine liest daraus nur Punkte und Flächen.
MODEL = {"obj", "stl"}

def safe_asset(name):
    """Wie `safe_name` in Display Engine (de-theme/src/package.rs): `assets/<name>`, Name aus
    Buchstaben und Ziffern jeder Schrift (auch z. B. Chinesisch) sowie - _ . und Leerzeichen,
    höchstens 128 Byte, beginnt nicht mit einem Punkt, kein „..“."""
    if not name.startswith("assets/"):
        return False
    rest = name[len("assets/"):]
    return (0 < len(rest.encode("utf-8")) <= 128
            and all(c.isalnum() or c in "-_. " for c in rest)
            and not rest.startswith(".") and ".." not in rest)


class _SafeAsset:
    @staticmethod
    def match(name):
        return safe_asset(name)


SAFE_ASSET = _SafeAsset()


def _magic_ok(ext, data):
    h = data[:16]
    if ext == "obj":
        # Text ohne Nullbytes mit mindestens einem Eckpunkt
        return b"\0" not in data and (data.startswith(b"v ") or b"\nv " in data)
    if ext == "stl":
        if len(data) >= 84 and 84 + 50 * int.from_bytes(data[80:84], "little") == len(data):
            return True
        return h.startswith(b"solid") and b"vertex" in data
    if ext == "png":
        return h.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return h.startswith(b"\xff\xd8\xff")
    if ext == "gif":
        return h[:6] in (b"GIF87a", b"GIF89a")
    if ext == "webp":
        return h[:4] == b"RIFF" and h[8:12] == b"WEBP"
    if ext == "bmp":
        return h[:2] == b"BM"
    if ext == "ttf":
        return h[:4] in (b"\x00\x01\x00\x00", b"true")
    if ext == "otf":
        return h[:4] in (b"OTTO", b"\x00\x01\x00\x00")
    if ext in ("mp4", "m4v", "mov", "m4a"):
        return data[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free")
    if ext in ("wmv", "wma"):
        return h.startswith(bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c"))
    if ext == "avi":
        return h[:4] == b"RIFF" and h[8:12] == b"AVI "
    if ext == "wav":
        return h[:4] == b"RIFF" and h[8:12] == b"WAVE"
    if ext == "mkv":
        return h[:4] == b"\x1a\x45\xdf\xa3"
    if ext == "mp3":
        return h[:3] == b"ID3" or (len(h) > 1 and h[0] == 0xFF and (h[1] & 0xE0) == 0xE0)
    if ext == "aac":
        return len(h) > 1 and h[0] == 0xFF and (h[1] & 0xF6) == 0xF0
    if ext == "flac":
        return h[:4] == b"fLaC"
    if ext == "ogg":
        return h[:4] == b"OggS"
    return False


def _png_size(data):
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def _strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)


class Result:
    def __init__(self):
        self.errors = []
        self.notes = []
        self.theme = None
        self.preview = None
        # Kurze Vorschau-Animation (preview.gif), freiwillig
        self.anim = None
        self.sha256 = None
        self.size = 0


def check(data, schema_path=None):
    """Prüft die Bytes einer .detheme-Datei. Gibt ein `Result` zurück, auch bei absichtlich
    kaputten Dateien (defekte Kompression, endlos verschachteltes JSON)."""
    r = Result()
    try:
        return _check(data, schema_path, r)
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, NotImplementedError, RuntimeError,
            ValueError, TypeError, AttributeError) as e:  # RecursionError ist ein RuntimeError
        r.errors.append(f"Die Datei ist beschädigt ({type(e).__name__}).")
        return r


def _check(data, schema_path, r):
    r.size = len(data)
    r.sha256 = hashlib.sha256(data).hexdigest()
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        r.errors.append("Keine gültige ZIP-/.detheme-Datei.")
        return r
    infos = z.infolist()
    if len(infos) > MAX_FILES:
        r.errors.append(f"Zu viele Dateien ({len(infos)}, höchstens {MAX_FILES}).")
        return r
    total = 0
    files = {}
    for i in infos:
        name = i.filename
        if i.is_dir():
            if name.rstrip("/") != "assets":
                r.errors.append(f"Unerwarteter Ordner „{name}“.")
            continue
        if name in files:
            r.errors.append(f"„{name}“ kommt doppelt vor.")
            continue
        if not (name in ("theme.json", "preview.png", "preview.gif") or SAFE_ASSET.match(name)) or ".." in name:
            r.errors.append(f"Nicht erlaubter Dateiname „{name}“.")
            continue
        if i.flag_bits & 0x1:
            r.errors.append(f"„{name}“ ist verschlüsselt.")
            continue
        if i.file_size > MAX_FILE_BYTES:
            r.errors.append(f"„{name}“ ist größer als 32 MB.")
            continue
        if i.compress_size and i.file_size / i.compress_size > MAX_RATIO:
            r.errors.append(f"„{name}“ ist verdächtig stark gepackt.")
            continue
        total += i.file_size
        if total > MAX_TOTAL_BYTES:
            r.errors.append("Alle Dateien zusammen sind größer als 96 MB.")
            return r
        with z.open(i) as f:
            files[name] = f.read(MAX_FILE_BYTES + 1)
    if r.errors:
        return r

    raw = files.pop("theme.json", None)
    if raw is None:
        r.errors.append("theme.json fehlt.")
        return r
    try:
        theme = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        r.errors.append(f"theme.json ist fehlerhaft: {e}")
        return r
    if not isinstance(theme, dict) or theme.get("format") != "detheme":
        r.errors.append("theme.json ist kein Display-Engine-Theme (format ≠ „detheme“).")
        return r
    r.theme = theme

    if schema_path and os.path.exists(schema_path):
        try:
            import jsonschema  # noqa: PLC0415

            with open(schema_path, encoding="utf-8") as f:
                schema = json.load(f)
            v = jsonschema.Draft202012Validator(schema)
            for e in sorted(v.iter_errors(theme), key=lambda e: list(e.path))[:10]:
                where = "/".join(str(p) for p in e.path) or "(oben)"
                r.errors.append(f"theme.json {where}: {e.message}")
        except ImportError:
            r.notes.append("jsonschema nicht installiert: Schema nicht geprüft.")

    canvas = theme.get("canvas") or {}
    w, h = canvas.get("width"), canvas.get("height")
    if not (isinstance(w, int) and isinstance(h, int) and 16 <= w <= MAX_CANVAS and 16 <= h <= MAX_CANVAS):
        r.errors.append("Leinwandgröße fehlt oder liegt außerhalb 16–4096.")

    preview = files.pop("preview.png", None)
    if preview is None:
        r.errors.append("preview.png fehlt. Speichere das Theme im Editor von Display Engine "
                        "neu oder nutze „Auf „Entdecken“ teilen“ in der Bibliothek.")
    elif len(preview) > MAX_PREVIEW_BYTES or _png_size(preview) is None:
        r.errors.append("preview.png ist kein PNG oder größer als 3 MB.")
    else:
        pw, ph = _png_size(preview)
        if not (1 <= pw <= MAX_CANVAS and 1 <= ph <= MAX_CANVAS):
            r.errors.append("preview.png hat eine unsinnige Größe.")
        r.preview = preview

    anim = files.pop("preview.gif", None)
    if anim is not None:
        if len(anim) > MAX_ANIM_BYTES or anim[:6] not in (b"GIF87a", b"GIF89a"):
            r.errors.append("preview.gif ist kein GIF oder größer als 4 MB.")
        else:
            aw = int.from_bytes(anim[6:8], "little")
            ah = int.from_bytes(anim[8:10], "little")
            if not (1 <= aw <= 1024 and 1 <= ah <= 1024):
                r.errors.append("preview.gif hat eine unsinnige Größe (höchstens 1024 Pixel).")
            else:
                r.anim = anim

    for name, b in files.items():
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in IMAGE | FONT | VIDEO | AUDIO | MODEL:
            r.errors.append(f"„{name}“: Dateiart „.{ext}“ ist nicht erlaubt.")
        elif not _magic_ok(ext, b):
            r.errors.append(f"„{name}“: Inhalt passt nicht zur Endung „.{ext}“.")

    used = {s for s in _strings(theme.get("layers", [])) if s.startswith("assets/")}
    audio = theme.get("audio")
    if isinstance(audio, dict) and isinstance(audio.get("src"), str):
        used.add(audio["src"])
    for u in sorted(used):
        if u not in files:
            r.errors.append(f"Das Theme verweist auf „{u}“, die Datei fehlt aber.")
    unused = sorted(set(files) - used)
    if unused:
        r.notes.append("Ungenutzte Dateien: " + ", ".join(unused[:10]))
    return r
