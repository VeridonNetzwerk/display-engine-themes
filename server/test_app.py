# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests für Server und Prüfregeln, ohne Netz:  python server/test_app.py"""

import http.client
import io
import json
import re
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile

TMP = tempfile.mkdtemp()
os.environ.update(DE_ENV_FILE=os.path.join(TMP, "keine.env"), DATA_DIR=TMP, ADMINS="chef", TRUST_PROXY="1",
                  PUBLIC_URL="https://themes.example.org", GITHUB_CLIENT_ID="x", GITHUB_CLIENT_SECRET="x",
                  GITHUB_BOT_TOKEN="x")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app  # noqa: E402
from app import detheme, ruleslib as rules  # noqa: E402


def text(t, x=0.1, y=0.1, **kw):
    return {"type": "text", "text": t, "rect": {"x": x, "y": y, "w": 0.3, "h": 0.1}, "style": {"size": 0.1}, **kw}


def package(layers, raw=None):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("theme.json", raw or json.dumps({"format": "detheme", "version": 1, "meta": {"name": "Test"},
                                                    "canvas": {"width": 480, "height": 480},
                                                    "layers": layers}))
        z.writestr("preview.png", b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\1\0\0\0\1\0")
    return b.getvalue()


GOOD = {"title": "A", "categories": ["minimal"], "details": {"style": "clean", "color": "red", "language": "en"}, "tags": ["English"],
        "description": "A clean theme with large rings."}


def codes(layers, **entry):
    return {f["code"] for f in rules.check(package(layers), {**GOOD, **entry})}


class Rules(unittest.TestCase):
    SENSOR = {"type": "sensor", "sensor": "cpu.load", "rect": {"x": 0.6, "y": 0.6, "w": 0.2, "h": 0.1}}

    def test_clean_theme(self):
        self.assertEqual(codes([text("Memory usage"), text("{cpu.name}", y=0.4), self.SENSOR]), set())

    def test_fixed_hardware(self):
        for t in ("Intel i5-10400", "NVIDIA RTX 3060", "R7 5800x", "32GB DDR4", "RX 6800", "Ryzen 7 5800X3D"):
            self.assertIn("hardware", codes([text(t), self.SENSOR]), t)
        for t in ("CPU", "GPU TEMP", "RAM", "GB", "AMD", "Cyberpunk 2077", "TURZX"):
            self.assertNotIn("hardware", codes([text(t), self.SENSOR]), t)

    def test_language(self):
        chinese = [text("内存使用率"), self.SENSOR]
        self.assertIn("language", codes(chinese))  # angegeben ist Englisch
        self.assertNotIn("language", codes(chinese, details={"language": "zh"}))
        self.assertIn("language", codes([text("CPU"), self.SENSOR], details={}))  # Angabe fehlt
        # Zwei verlesene Kana zwischen chinesischen Wörtern machen daraus kein Japanisch.
        self.assertEqual(app.ruleslib.script_of(["のて", "功率", "温度", "网络", "上行"]), "Chinesisch")
        self.assertEqual(app.ruleslib.script_of(["冬のバルコニー"]), "Japanisch")
        # Nur Kürzel, Werte und Uhrzeit: keine Sprache, nie von selbst Englisch.
        self.assertEqual(app.ruleslib.static_language({"layers": [text("CPU"), self.SENSOR]}), "none")
        self.assertEqual(app.ruleslib.static_language({"layers": [text("Memory usage")]}), "en")

    def test_entry(self):
        self.assertIn("field", codes([text("Memory"), self.SENSOR], details={"motif": "city"}))
        self.assertIn("category", codes([text("Memory"), self.SENSOR], categories=[]))
        self.assertIn("author", codes([text("Memory"), self.SENSOR], ported_from="TURZX", original_author="Unknown"))

    def test_other(self):
        self.assertIn("time", codes([text("12:34"), self.SENSOR]))
        self.assertIn("token", codes([text("{cpu.modell}"), self.SENSOR]))
        self.assertIn("outside", codes([text("Memory", x=1.2), self.SENSOR]))
        self.assertIn("overlap", codes([text("Memory"), text("Storage", x=0.11), self.SENSOR]))
        self.assertEqual(rules.check(b"kaputt", GOOD)[0]["code"], "broken")

    def test_questions_match_server(self):
        self.assertEqual(rules.QUESTIONS, app.QUESTIONS)


class Duplicates(unittest.TestCase):
    def test_same_variant_other(self):
        import worker
        full = (1 << 128) - 1
        one = {"title": "Eins", "preview": f"{full:x}", "pics": [f"{full:x}"], "color": [10] * 48, "shape": 1.5}
        index = {"p-1": one, "p-2": dict(one, title="Rot", color=[90] * 48),
                 "p-3": dict(one, title="Fremd", preview="f0f0", pics=["0"])}
        out = worker.duplicates("s-9", one, index)
        self.assertEqual([(f["code"], "Eins" in f["text"], "Rot" in f["text"], "Fremd" in f["text"]) for f in out],
                         [("ai-duplicate", True, False, False), ("ai-similar", False, True, False)])
        self.assertEqual(worker.duplicates("p-1", one, {"p-1": one}), [])

    def test_related(self):
        import worker
        self.assertTrue(worker.related("2B (YoRHa)", "2bnierautomata"))
        self.assertTrue(worker.related("Kirby series", "kirbygame"))
        self.assertFalse(worker.related("The Destined One", "themeatheme"))

    def test_identify_needs_agreement(self):
        import worker

        def fake(names, correct):
            it = iter(names)
            return lambda prompt, png, effort: ({"character": next(it), "work": "", "sure": 90} if prompt == worker.WHO
                                                else {"correct": correct, "sure": 90})
        self.assertEqual(worker.identify([b""], fake(["Miku", "Miku", "Miku"], True))[2], 90)
        self.assertEqual(worker.identify([b""], fake(["Miku", "", ""], True))[2], 54)
        self.assertEqual(worker.identify([b""], fake(["Miku", "Miku", "Miku"], False)), ("", "", 0))

    def test_suggestions(self):
        import worker

        entry = {"tags": ["neon"], "categories": ["minimal"], "details": {"color": "red", "style": "clean"}}
        answer = {"color": ["Red", "off-white", "black"], "style": "clean", "tags": "neon, city",
                  "category": "nonsense", "game": "Kirby"}
        got = {x["field"]: x["value"] for x in worker.suggest(b"", entry, lambda prompt, png: answer)}
        # Nur alltägliche Farben, nichts Unverändertes, keine Fragen, die es in der Kategorie nicht gibt.
        self.assertEqual(got, {"color": "red, black", "tags": "neon, city"})


class Displays(unittest.TestCase):
    def test_one_per_address_and_enough_after_three(self):
        d = app.DisplayReports(tempfile.mkdtemp())
        item = {"model": "x", "ok": True, "ip_hash": "a"}
        self.assertTrue(d.add(item))
        self.assertFalse(d.add(dict(item, ok=False)))
        d.add(dict(item, ip_hash="b"))
        self.assertTrue(d.ask("x"))
        d.add(dict(item, ip_hash="c"))
        self.assertFalse(d.ask("x"))
        self.assertTrue(d.ask("y"))
        # eine Adresse kann nicht jedes Modell durchmelden, Verwerfen öffnet die Frage wieder
        for m in ("m1", "m2", "m3"):
            self.assertTrue(d.add(dict(item, ip_hash="spam", model=m)))
        self.assertFalse(d.add(dict(item, ip_hash="spam", model="m4")))
        d.drop("x")
        self.assertTrue(d.ask("x"))
        self.assertEqual(app.address_key("2001:db8::1"), app.address_key("2001:db8::ffff"))
        self.assertNotEqual(app.address_key("10.0.0.1"), app.address_key("10.0.0.2"))


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.STORE, app.VOTES = app.Store(TMP), app.Votes(TMP)
        app.EXTRACTS = app.Extracts(TMP)
        app.AI_REPORTS = app.AiReports(TMP)
        app.DISPLAYS = app.DisplayReports(TMP)
        app.REPORTS, app.STATS = app.Reports(TMP), app.Stats(TMP)
        app.published_entries = lambda: [dict(GOOD, id="a", preview="previews/a.png"),
                                         dict(GOOD, id="b", preview="previews/b.png")]
        app.discord = lambda *a, **k: None
        app.log = lambda *a: None
        users = {"gut": {"login": "neu", "id": 1, "created_at": "2020-01-01T00:00:00Z"}}
        app.USERS.get = lambda t: users.get(t)
        cls.srv = app.Server(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        for sid, login, exp in (("c" * 24, "chef", 99), ("w" * 24, "weg", 99), ("a" * 24, "chef", -1)):
            app.SESSIONS[sid] = {"sid": sid, "login": login, "csrf": "geheim", "expires": time.time() + exp}

    def setUp(self):
        app.API_RATE.hits.clear()
        app.SUBMIT_RATE.hits.clear()

    def go(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=20)
        c.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
        r = c.getresponse()
        return r.status, r.read().decode("utf-8", "replace"), r.headers

    def submit(self, data, **h):
        return self.go("POST", "/api/submissions", data, **{
            "Authorization": "Bearer gut", "X_DE_Title": "Test", "X_DE_License": next(iter(app.LICENSES)),
            "X_DE_Categories": "gaming", **h})

    def test_admin_needs_session(self):
        for p in ("/admin", "/admin/katalog", "/admin/meldungen", "/admin/begriffe"):
            self.assertEqual(self.go("GET", p)[0], 303)
            self.assertEqual(self.go("GET", p, Cookie="de_admin=" + "a" * 24)[0], 303, "abgelaufen")
            self.assertEqual(self.go("GET", p, Cookie="de_admin=" + "w" * 24)[0], 303, "kein Admin mehr")

    def test_display_answers(self):
        app.REPORT_RATE.hits.clear()
        body = json.dumps({"model": "turzx-x", "ok": False, "name": "<b>", "usb": "1cbe:0092"})
        self.assertEqual(self.go("POST", "/api/displays", body)[0], 201)
        self.assertEqual(self.go("POST", "/api/displays", '{"model": "../x", "ok": true}')[0], 400)
        self.assertEqual(json.loads(self.go("GET", "/api/displays?model=turzx-x")[1]), {"ask": True})
        _, page, _ = self.go("GET", "/admin/displays", Cookie="de_admin=" + "c" * 24)
        self.assertIn("geht nicht", page)
        self.assertNotIn("<b></h2>", page)

    def test_review_mode(self):
        app.STORE.subs.clear()
        ids = []
        for i in range(3):
            st, body, _ = self.submit(package([text(f"Nummer {i}")]), X_DE_Title=f"Thema{i}")
            self.assertEqual(st, 201, body)
            ids.append(json.loads(body)["id"])
        for i, sid in enumerate(ids):
            app.STORE.subs[sid]["created"] = f"2026-01-0{i + 1}T00:00:00Z"
        cookie = "de_admin=" + "c" * 24
        _, page, _ = self.go("GET", "/admin", Cookie=cookie)
        at = [page.index(f"/admin/s/{sid}") for sid in ids]
        self.assertEqual(at, sorted(at), "älteste zuerst")
        _, page, _ = self.go("GET", f"/admin/s/{ids[1]}", Cookie=cookie)
        self.assertIn("Theme 2 von 3", page)
        self.assertIn(f'id="rprev" href="/admin/s/{ids[0]}"', page)
        self.assertIn(f'id="rnext" href="/admin/s/{ids[2]}"', page)

        def reject(sid):
            st, _, h = self.go("POST", f"/admin/s/{sid}/reject", "csrf=geheim&reason=nein", Cookie=cookie,
                               Content_Type="application/x-www-form-urlencoded")
            self.assertEqual(st, 303)
            return h["Location"]

        self.assertEqual(reject(ids[1]), f"/admin/s/{ids[2]}")
        self.assertEqual(reject(ids[2]), f"/admin/s/{ids[0]}", "danach die übersprungenen")
        self.assertEqual(reject(ids[0]), "/admin")

    def test_catalog(self):
        st, page, _ = self.go("GET", "/admin/katalog", Cookie="de_admin=" + "c" * 24)
        self.assertEqual(st, 200)
        self.assertIn("werden noch geladen", page)
        data = package([text("RTX 3060")])
        e = dict(GOOD, id="a", sha256="1" * 64, preview="previews/a.png")
        old, app.published_entries = app.published_entries, lambda: [e]
        self.addCleanup(setattr, app, "published_entries", old)
        app.EXTRACTS.put(e, data)
        self.assertIn("Feste Hardware", self.go("GET", "/admin/katalog", Cookie="de_admin=" + "c" * 24)[1])
        self.assertIsNone(app.EXTRACTS.get(dict(e, sha256="2" * 64)), "neue Fassung")

    def test_edit_published(self):
        e = dict(GOOD, id="a", title="Alt", sha256="1" * 64, preview="previews/a.png")
        saved = []
        old = app.published_entries, app.update_meta, app.CFG.bot_token
        app.published_entries, app.update_meta, app.CFG.bot_token = lambda: [e], lambda sub, by: saved.append(sub), ""
        self.addCleanup(lambda: (setattr(app, "published_entries", old[0]), setattr(app, "update_meta", old[1]),
                                 setattr(app.CFG, "bot_token", old[2])))
        cookie = "de_admin=" + "c" * 24
        st, page, _ = self.go("GET", "/admin/theme/a", Cookie=cookie)
        self.assertEqual(st, 200)
        self.assertIn('action="/admin/theme/a/edit"', page)
        csrf = page.split('name="csrf" value="')[1].split('"')[0]
        st, _, _ = self.go("POST", "/admin/theme/a/edit", f"csrf={csrf}&title=Neu&tags=x%2C+y", Cookie=cookie,
                           Content_Type="application/x-www-form-urlencoded")
        self.assertEqual(st, 303)
        self.assertEqual((saved[0]["title"], saved[0]["tags"]), ("Neu", ["x", "y"]))

    def test_csrf(self):
        for token in ("", "falsch", "%C3%A4"):
            self.assertEqual(self.go("POST", "/admin/entsperren", f"csrf={token}&uid=1", Cookie="de_admin=" + "c" * 24)[0], 403)

    def test_oauth_state_needs_same_browser(self):
        _, _, h = self.go("GET", "/admin/login")
        state = h["Set-Cookie"].split("de_state=")[1].split(";")[0]
        st, page, _ = self.go("GET", f"/admin/callback?code=x&state={state}")
        self.assertEqual(st, 400)
        self.assertIn("abgelaufen", page)

    def test_forwarded_for_cannot_be_faked(self):
        app.API_RATE.per_hour, old = 3, app.API_RATE.per_hour
        try:
            got = [self.go("GET", "/api/health", X_Forwarded_For=f"1.1.1.{i}, 9.9.9.9")[0] for i in range(5)]
        finally:
            app.API_RATE.per_hour = old
        self.assertEqual(got, [200, 200, 200, 429, 429])

    def test_rate_limit_survives_flood(self):
        r = app.RateLimit(1)
        r.ok("ziel")
        for i in range(20050):
            r.ok(i)
            r.hits["ziel"] = [time.time()]
        self.assertFalse(r.ok("ziel"))

    def test_submit(self):
        self.assertEqual(self.submit(package([]), Authorization="Bearer falsch")[0], 401)
        st, body, _ = self.submit(package([text("RTX 3060")]),
                                  X_DE_Details=json.dumps({"game": "Kirby", "style": "clean", "color": "red", "language": "none"}))
        self.assertEqual(st, 201, body)
        sub = app.STORE.get(json.loads(body)["id"])
        self.assertEqual(sub["details"], {"game": "Kirby", "color": "red", "language": "none"})
        for p in ("/admin", "/admin/s/" + sub["id"]):
            st, page, _ = self.go("GET", p, Cookie="de_admin=" + "c" * 24)
            self.assertEqual(st, 200)
            self.assertIn("Feste Hardware", page)

    def test_album(self):
        names = [app.album_name(t) for t in ("Night Owl (800x480)", "Night Owl (462x1920)", "Slate Hardware Large",
                                             "Large")]
        self.assertEqual(names, ["Night Owl", "Night Owl", "Slate Hardware", "Large"])
        ids = []
        for size in ("800x480", "480x480", "720x1280"):
            st, body, _ = self.submit(package([]), X_DE_Title=f"Owl ({size})")
            self.assertEqual(st, 201, body)
            ids.append(json.loads(body)["id"])
        cookie = "de_admin=" + "c" * 24
        page = self.go("GET", "/admin", Cookie=cookie)[1]
        link = re.search(r'href="/admin/album/([a-f0-9]{16})"', page)
        self.assertIsNotNone(link)
        self.assertIn(link[1], ids)
        st, page, _ = self.go("GET", "/admin/album/" + link[1], Cookie=cookie)
        self.assertEqual(st, 200)
        for i in ids:
            self.assertIn(f"s_{i}", page)

        def post(action, body):
            return self.go("POST", f"/admin/album/{link[1]}/{action}", "csrf=geheim&" + body, Cookie=cookie,
                           Content_Type="application/x-www-form-urlencoded")

        post("reject", f"s_{ids[0]}=1")
        self.assertEqual(app.STORE.get(ids[0])["status"], "pending", "ohne Grund nichts")
        post("reject", f"s_{ids[1]}=1&reason=nein")
        self.assertEqual([app.STORE.get(i)["status"] for i in ids], ["pending", "rejected", "pending"])
        done = []
        old, app.publish_bg = app.publish_bg, lambda sid, by: done.append(sid)
        try:
            post("approve", f"s_{ids[0]}=1&s_{ids[2]}=1")
            for _ in range(100):
                if len(done) == 2:
                    break
                time.sleep(0.02)
        finally:
            app.publish_bg = old
        self.assertEqual(sorted(done), sorted([ids[0], ids[2]]))

    def test_apply_edit(self):
        sub = {"title": "Alt", "tags": ["x"]}
        app.apply_edit(sub, {"title": "Neu", "tags": "a, b", "description": "d"})
        self.assertEqual((sub["title"], sub["tags"], sub["description"]), ("Neu", ["a", "b"], "d"))

    def test_false_origin(self):
        st, body, _ = self.submit(package([]), X_DE_Origin="Fan%20art%2C%20own%20theme%20layout",
                                  X_DE_Original_Author="Unknown")
        self.assertEqual(st, 201, body)
        sid = json.loads(body)["id"]
        app.drop_false_origin(app.STORE)
        self.assertEqual(app.STORE.get(sid)["ported_from"], "")

    def test_worker(self):
        self.assertEqual(self.go("GET", "/api/worker/next", Authorization="Bearer x")[0], 404, "ohne WORKER_KEY aus")
        app.CFG.worker_key = key = "k" * 48
        self.addCleanup(setattr, app.CFG, "worker_key", "")
        for wrong in ("", "Bearer x", "Bearer " + "k" * 47):
            self.assertEqual(self.go("GET", "/api/worker/next", Authorization=wrong)[0], 401)
        old, app.published_theme = app.published_theme, lambda e: None  # kein Netz
        self.addCleanup(setattr, app, "published_theme", old)
        self.submit(package([text("Memory")]), X_DE_Title="Worker")
        a = {"Authorization": "Bearer " + key}
        while True:
            job = json.loads(self.go("GET", "/api/worker/next", **a)[1])
            if job["entry"]["title"] == "Worker":
                break
            self.report(a, job, [])
        after = json.loads(self.go("GET", "/api/worker/next?skip=" + job["job"], **a)[1])
        self.assertNotEqual(after.get("job"), job["job"])
        self.assertEqual(set(job["entry"]), set(app.WORKER_FIELDS), "keine Kontodaten")
        self.assertEqual(self.go("GET", "/api/worker/theme?job=" + job["job"], **a)[0], 200)
        self.assertEqual(self.go("GET", "/api/worker/theme?job=../server.env", **a)[0], 404)
        jobs = json.loads(self.go("GET", "/api/worker/list", **a)[1])["jobs"]
        self.assertIn(job["job"], [j["job"] for j in jobs])
        self.assertEqual(set(jobs[0]), {"job", "sha256", "title"})
        for bad in ("x", [{"level": "ok", "text": "a"}], [{"level": "problem"}]):
            self.assertEqual(self.report(a, job, bad), 400)
        self.assertEqual(self.report(a, dict(job, sha256="0"), []), 400)
        self.assertEqual(self.report(a, job, [{"level": "unsure", "code": "ai", "text": "<script>böse</script>"}]), 201)
        # Vorschläge: nur bekannte Felder und alltägliche Farben, und sie stehen im eigenen Reiter.
        self.assertEqual(app.clean_suggestions([{"field": "color", "value": "off-white"},
                                                {"field": "color", "value": "Weiß, off-white"},
                                                {"field": "language", "value": "Japanisch"},
                                                {"field": "hack", "value": "x"}]),
                         [{"field": "color", "value": "white"}, {"field": "language", "value": "ja"}])
        self.assertEqual(self.report(a, job, [{"level": "unsure", "code": "ai", "text": "<script>böse</script>"}],
                                     [{"field": "tags", "value": "Neon, Stadt"}]), 201)
        admin = {"Cookie": "de_admin=" + "c" * 24}
        self.assertIn("Neon, Stadt", self.go("GET", "/admin/vorschlaege", **admin)[1])
        st = self.go("POST", "/admin/vorschlag", f"csrf=geheim&job={job['job']}&act=take&s_0=1",
                     Content_Type="application/x-www-form-urlencoded", **admin)[0]
        self.assertEqual(st, 303)
        self.assertEqual(app.STORE.get(job["job"][2:])["tags"], ["Neon", "Stadt"])
        self.assertEqual(app.AI_REPORTS.suggestions(), {})
        # Rückfrage: erscheint als Chat, die Antwort steht danach im Theme.
        body = {"job": job["job"], "sha256": job["sha256"], "findings": [{"level": "unsure", "code": "ai", "text": "<script>böse</script>"}], "v": app.AI_VERSION,
                "questions": [{"field": "tags", "text": "Ist das eine Stadt?", "options": ["Stadt"]},
                              {"field": "hack", "text": "x"}]}
        self.assertEqual(self.go("POST", "/api/worker/report", json.dumps(body), **a)[0], 201)
        self.assertIn("Ist das eine Stadt?", self.go("GET", "/admin/vorschlaege", **admin)[1])
        st = self.go("POST", "/admin/antwort", f"csrf=geheim&job={job['job']}&i=0&option=Nacht",
                     Content_Type="application/x-www-form-urlencoded", **admin)[0]
        self.assertEqual(st, 303)
        self.assertEqual(app.STORE.get(job["job"][2:])["tags"], ["Neon", "Stadt", "Nacht"])
        self.assertEqual(app.AI_REPORTS.questions(), {})
        sid = job["job"][2:]
        page = self.go("GET", "/admin/s/" + sid, Cookie="de_admin=" + "c" * 24)[1]
        self.assertIn("&lt;script&gt;böse", page)
        self.assertNotIn("<script>böse", page)
        # Der Schlüssel öffnet sonst nichts und entscheidet nichts.
        self.assertEqual(self.go("GET", "/admin", **a)[0], 303)
        self.assertEqual(self.go("POST", f"/admin/s/{sid}/approve", "csrf=geheim", **a)[0], 403)
        self.assertEqual(app.STORE.get(sid)["status"], "pending")

    def report(self, a, job, found, suggestions=(), v=app.AI_VERSION):
        body = {"job": job["job"], "sha256": job["sha256"], "findings": found, "v": v,
                "suggestions": list(suggestions)}
        return self.go("POST", "/api/worker/report", json.dumps(body), **a)[0]

    def test_broken_uploads(self):
        deep = b'{"format":"detheme","layers":' + b"[" * 200000 + b"]" * 200000 + b"}"
        cut = bytearray(package([text("Memory " * 500)]))
        cut[60:90] = b"\xff" * 30
        for data in (b"", b"PK\x05\x06", bytes(cut), package([], raw=deep), package([], raw=b'{"format":"detheme","canvas":[1]}')):
            self.assertTrue(detheme.check(data, app.SCHEMA).errors)
            self.assertIn(self.submit(data)[0], (422, 429))


if __name__ == "__main__":
    unittest.main()
