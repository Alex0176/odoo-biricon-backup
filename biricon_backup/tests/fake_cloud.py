# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stand-in for the Biricon Cloud server following protocol v1.

Everything in memory, standard library + ``cryptography`` only.  Used by the
tests of the public module; it is NOT the real server and knows no customers,
prices or payments (the catalogue below is test data).

    server = FakeCloud().start()        # 127.0.0.1, random port
    server.url                          # "http://127.0.0.1:<port>"
    server.koppeln(instanz_id)          # what the customer does in the portal
    server.freischalten(bestellung_id)  # what an incoming payment does
    server.stop()
"""
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lib import bb_crypto as C
    from lib import bb_proto as P
else:
    from ..lib import bb_crypto as C
    from ..lib import bb_proto as P

GRENZEN = {"chunk_max_bytes": 8388608, "has_max": 1000, "refs_max_bytes": 67108864,
           "json_max_bytes": 65536, "objekt_max_bytes": 65536, "parallel_max": 2,
           "stapel_max_bytes": 8388608, "stapel_max_chunks": 256}
# protocol extensions (PROTOKOLL_v1_ERWEITERUNG.md) this fake can speak; a test
# switches them on with FakeCloud(faehigkeiten=ERWEITERUNGEN)
ERWEITERUNGEN = ["stapel_upload", "upload_dienst", "bandbreite_profil",
                 "unveraenderlich", "zweitstandort", "repo_status", "plan_aendern"]
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
BEFUNDE_ROT = {"lauf_fehlgeschlagen", "lauf_abgebrochen", "pg_dump_fehler", "commit_fehlt",
               "pruefung_fehlgeschlagen", "wiederherstellung_fehlgeschlagen", "filestore_beschaedigt"}
WEICHE_CODES = ("ddl_wartet", "ddl_laeuft", "modul_update_laeuft", "last_zu_hoch", "zeit_ueberschritten")


class Antwort(Exception):
    def __init__(self, status, code, meldung="", **mehr):
        self.status, self.code, self.meldung, self.mehr = status, code, meldung or code, mehr


class FakeCloud:

    def __init__(self, server_id="bbs-test-0001", server_seed=bytes(range(0x80, 0xa0)),
                 token_sekunden=3600, faehigkeiten=()):
        self.faehigkeiten = list(faehigkeiten)
        self.drossel = {"parallel_max": 2, "bytes_je_sekunde": None}    # answer of /sitzung
        self.daten_url = None           # E1: own address of the data plane
        self.daten_httpd = None
        self.unveraenderlich_tage = 0   # E8.2
        self.berichte_roh = {}          # lauf_id -> dict as received
        self.plan_meldungen = []        # bodies of POST /plan, in the order received
        self.server_id = server_id
        self.seed = server_seed
        self.pub = P.pub_roh(server_seed)
        self.token_key = os.urandom(32)
        self.token_sekunden = token_sekunden
        self.sperre = threading.RLock()
        self.instanzen = {}     # id -> dict
        self.nach_pub = {}      # pub bytes -> id
        self.nonces = {}        # (instanz, nonce) -> time
        self.bestellungen = {}  # id -> dict
        self.idempotenz = {}    # (instanz, key) -> bestellung_id
        self.repos = {}         # id -> dict (chunks, objekte, refs, snapshots)
        self.berichte = {}      # lauf_id -> (canonical bytes, answer)
        self.abbrueche = {}     # plan_id -> consecutive soft aborts
        self.wcodes = {}        # sha256(code) -> {"repos": [...], "bis": t, "rest": n}
        self.zeit_versatz = 0   # test hook: server clock offset in seconds
        self.ausgelastet = 0    # test hook: answer 429 ausgelastet this many times (data plane)
        self.stoerung = 0       # test hook: answer 503 this many times (data plane)
        self.gezaehlt = {}      # path kind -> number of calls
        # E11: restore test of the cloud (capability "wiederherstellungstest")
        self.runner_sk = bytes(range(0x20, 0x40))
        self.test_einwilligung = {"version": "2026-12", "text": "Consent text of the provider.", "url": None}
        self.test_optionen = [{"code": "test-taeglich", "name": "Restore test daily", "beschreibung": "x",
                               "rhythmus": "taeglich", "preis_netto": "5.00", "waehrung": "EUR",
                               "laufzeit_monate": 12}]
        self.siegel = {}        # repo_id -> sealed key as received
        self.siegel_roh = []    # every body of a deposit as received (to prove no plain key arrives)
        self.tests = {}         # repo_id -> list of tests (newest first)
        self.test_pdfs = {}     # test_id -> bytes
        self.pakete = [
            {"code": "test-10", "name": "Test 10 GB", "beschreibung": "Test package",
             "art": "neu", "quota_bytes": 10 * 1024 ** 3, "laufzeit_monate": 12,
             "preis_netto": "10.00", "waehrung": "EUR", "steuer_hinweis": "plus VAT",
             "ueberwachung": True, "repos_max": 2, "test": True,
             "aufbewahrung": {"letzte": 7, "taeglich": 14, "woechentlich": 8, "monatlich": 12,
                              "jaehrlich": 0, "mindest_tage": 14}},
            {"code": "test-klein", "name": "Test tiny", "beschreibung": "1 MiB quota",
             "art": "neu", "quota_bytes": 1024 ** 2, "laufzeit_monate": 1,
             "preis_netto": "1.00", "waehrung": "EUR", "steuer_hinweis": "plus VAT",
             "ueberwachung": False, "repos_max": 1, "test": True,
             "aufbewahrung": {"letzte": 3, "taeglich": 0, "woechentlich": 0, "monatlich": 0,
                              "jaehrlich": 0, "mindest_tage": 0}},
            {"code": "test-plus", "name": "Test extension", "beschreibung": "needs a customer",
             "art": "quota_plus", "quota_bytes": 1024 ** 3, "laufzeit_monate": 12,
             "preis_netto": "5.00", "waehrung": "EUR", "steuer_hinweis": "plus VAT",
             "ueberwachung": False, "repos_max": 0, "test": True, "aufbewahrung": {}},
        ]
        self.httpd = None

    # -- lifecycle

    def start(self, port=0):
        cloud = self

        class H(_Handler):
            c = cloud
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="fake-cloud").start()
        return self

    def daten_dienst_starten(self):
        """E1: serve the data plane on a second port; the main port then
        refuses ``/repo/...`` so that a test sees which address was used."""
        cloud = self

        class H(_Handler):
            c = cloud
            nur_daten = True
        self.daten_httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.daten_httpd.daemon_threads = True
        self.daten_url = "http://127.0.0.1:%d" % self.daten_httpd.server_address[1]
        threading.Thread(target=self.daten_httpd.serve_forever, daemon=True,
                         name="fake-cloud-daten").start()
        return self.daten_url

    def zweit_abgleichen(self, repo_id):
        """E8.3: copy the repository to the 'second site' as it is now."""
        with self.sperre:
            r = self.repos[repo_id]
            r["zweit"] = {"chunks": dict(r["chunks"]), "objekte": dict(r["objekte"]),
                          "refs": dict(r["refs"]), "snapshots": dict(r["snapshots"]),
                          "abgeglichen": P.zeit_text(self.jetzt())}

    def stop(self):
        for name in ("httpd", "daten_httpd"):
            h = getattr(self, name)
            if h:
                h.shutdown()
                h.server_close()
                setattr(self, name, None)

    def jetzt(self):
        return int(time.time()) + self.zeit_versatz

    # -- test hooks (what portal, payment and support do on the real server)

    def koppeln(self, instanz_id, kunde="Test Customer"):
        with self.sperre:
            i = self.instanzen[instanz_id]
            i.update(status="aktiv", kunde={"name": kunde}, kopplung=None)

    def freischalten(self, bestellung_id):
        with self.sperre:
            b = self.bestellungen[bestellung_id]
            b["status"] = "freigeschaltet"
            i = self.instanzen[b["instanz"]]
            p = next(p for p in self.pakete if p["code"] == b["paket"])
            i["abo"] = {"status": "aktiv", "paket": p["code"], "quota_bytes": p["quota_bytes"],
                        "gueltig_bis": P.zeit_text(self.jetzt() + 86400 * 30 * p["laufzeit_monate"]),
                        "karenz_bis": P.zeit_text(self.jetzt() + 86400 * 30 * (p["laufzeit_monate"] + 1)),
                        "ueberwachung": p["ueberwachung"], "repos_max": p["repos_max"]}
            if b.get("test"):       # E11: the restore test was ordered with it
                i["test"] = b["test"]
            if i["status"] == "unbestaetigt":   # order with billing data creates the customer
                i.update(status="aktiv", kunde={"name": (b.get("rechnung") or {}).get("firma") or "?"},
                         kopplung=None)

    # -- E11 helpers for the tests

    def runner_pub(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        return X25519PrivateKey.from_private_bytes(self.runner_sk).public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)

    def siegel_oeffnen(self, repo_id):
        """What only the test runner can do: open the sealed key."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        v = self.siegel[repo_id]
        epk, pub = P.b64u_dec(v["epk"]), self.runner_pub()
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=epk + pub,
                   info=b"biricon-backup/v1/testschluessel").derive(
            X25519PrivateKey.from_private_bytes(self.runner_sk).exchange(X25519PublicKey.from_public_bytes(epk)))
        aad = b"BBT1\n" + P.kanonisch({"repo": repo_id, "runner_key_id": v["runner_key_id"], "v": 1})
        return AESGCM(key).decrypt(P.b64u_dec(v["nonce"]), P.b64u_dec(v["ct"]), aad).decode()

    def test_anlegen(self, repo_id, snapshot, status="bestanden", grund=None, pdf=b"%PDF-1.4 test report",
                     signieren=True, **mehr):
        """A finished test of the series, signed like the real server does."""
        tid = P.neue_uuid()
        jetzt = self.jetzt()
        ok = status == "bestanden"
        pruefungen = [{"code": "wiederherstellung", "ok": ok, "wert": None, "soll": None},
                      {"code": "module", "ok": ok, "wert": "141", "soll": "141"}]
        t = {"test_id": tid, "snapshot": snapshot, "stand": P.zeit_text(jetzt - 7200), "status": status,
             "grund": grund, "angelegt": P.zeit_text(jetzt - 3600), "test_start": P.zeit_text(jetzt - 3000),
             "test_ende": P.zeit_text(jetzt - 2000), "dauer_s": 1000, "wiederherstellung_s": 432,
             "phasen": [{"code": "datenbank", "dauer_s": 300}],
             "funktioniert": {"status": "ok", "beleg": "Snapshot %s received, receipt signed." % snapshot},
             "getestet": {"status": "ok" if ok else "rot", "beleg": "Restored and checked, 7 screenshots."
                          if ok else "The restore failed."},
             "aktuell": {"status": "gelb", "beleg": "Snapshot was 40 h old at the test (limit 36 h)."},
             "pruefungen": pruefungen, "juengster_beleg": None, "fotos": 7 if ok else 0,
             "pdf": None, "bericht_geloescht": None, "nachweis": None}
        if status == "ausgefallen":
            t.update(test_start=None, test_ende=None, dauer_s=0, wiederherstellung_s=0, pruefungen=[],
                     funktioniert={"status": "ok", "beleg": "x"}, getestet={"status": "gelb", "beleg": "No test."})
        elif pdf is not None:
            self.test_pdfs[tid] = pdf
            t["pdf"] = {"sha256": hashlib.sha256(pdf).hexdigest(), "bytes": len(pdf)}
            daten = {"v": 1, "server_id": self.server_id, "key_id": P.key_id(self.pub), "test_id": tid,
                     "repo": repo_id, "snapshot": snapshot, "ergebnis": status,
                     "pdf_sha256": t["pdf"]["sha256"], "signiert": P.zeit_text(jetzt)}
            sig = P.signieren(self.seed if signieren else bytes(32), b"BBP1\n" + P.kanonisch(daten))
            t["nachweis"] = {"daten": daten, "signatur": P.b64u(sig)}
        t.update(mehr)
        with self.sperre:
            self.tests.setdefault(repo_id, []).insert(0, t)
        return t

    def abo_setzen(self, instanz_id, status):
        with self.sperre:
            self.instanzen[instanz_id]["abo"]["status"] = status

    def sperren(self, instanz_id):
        with self.sperre:
            self.instanzen[instanz_id]["status"] = "gesperrt"

    def wcode_erzeugen(self, instanz_id, stunden=72, nutzungen=20):
        roh = os.urandom(12)
        code = C.wcode_text(roh)
        with self.sperre:
            repos = [r for r, d in self.repos.items() if d["instanz"] == instanz_id]
            self.wcodes[hashlib.sha256(code.encode()).hexdigest()] = {
                "repos": repos, "bis": self.jetzt() + stunden * 3600, "rest": nutzungen}
        return "-".join((code[:5], code[5:10], code[10:15], code[15:]))

    def belegt(self, instanz_id):
        return sum(d["belegt"] for d in self.repos.values() if d["instanz"] == instanz_id)

    # -- tokens: HMAC, checked without any state

    def token_neu(self, instanz, repos, zweck, sekunden=None, standort="haupt"):
        daten = P.b64u(P.kanonisch({"i": instanz, "r": repos, "z": zweck, "s": standort,
                                    "e": self.jetzt() + (self.token_sekunden if sekunden is None else sekunden)}))
        mac = P.b64u(hmac.new(self.token_key, daten.encode(), hashlib.sha256).digest())
        return daten + "." + mac

    def token_lesen(self, kopf):
        m = re.match(r"^Bearer ([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)$", kopf or "")
        if not m:
            raise Antwort(401, "token_ungueltig")
        mac = P.b64u(hmac.new(self.token_key, m.group(1).encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(mac, m.group(2)):
            raise Antwort(401, "token_ungueltig")
        t = json.loads(P.b64u_dec(m.group(1)))
        if t["e"] < self.jetzt():
            raise Antwort(401, "token_abgelaufen")
        return t


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    c = None

    def log_message(self, *a):
        pass

    # -- plumbing

    def _senden(self, status, obj=None, roh=None, kopf=None):
        daten = roh if roh is not None else P.kanonisch(obj)
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream" if roh is not None
                         else "application/json")
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (kopf or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(daten)

    def _body(self, grenze):
        n = int(self.headers.get("Content-Length") or 0)
        if n > grenze:
            # drain a bounded amount so that the client sees the answer
            rest = n
            while rest > 0:
                rest -= len(self.rfile.read(min(rest, 65536)))
            raise Antwort(413, "zu_gross")
        return self.rfile.read(n) if n else b""

    def _json(self, body):
        try:
            obj = json.loads(body or b"{}")
        except ValueError:
            raise Antwort(400, "ungueltig", feld="body")
        if not isinstance(obj, dict):
            raise Antwort(400, "ungueltig", feld="body")
        return obj

    def _handle(self, methode):
        c = self.c
        try:
            u = urllib.parse.urlsplit(self.path)
            if not u.path.startswith(P.API + "/"):
                raise Antwort(404, "unbekannt")
            pfad = u.path[len(P.API):]
            q = dict(urllib.parse.parse_qsl(u.query))
            if pfad.startswith("/repo/") and pfad != "/repo/uebernehmen":
                if c.daten_url and not getattr(self, "nur_daten", False):
                    self._body(1 << 24)
                    raise Antwort(404, "nicht_gefunden")
                return self._daten(methode, pfad, q)
            if getattr(self, "nur_daten", False):
                self._body(1 << 20)
                raise Antwort(404, "nicht_gefunden")
            body = self._body(GRENZEN["json_max_bytes"])
            self._steuerung(methode, pfad, q, body)
        except Antwort as a:
            obj = {"ok": False, "code": a.code, "meldung": a.meldung}
            obj.update(a.mehr)
            kopf = {"Retry-After": str(a.mehr["retry"])} if "retry" in a.mehr else None
            obj.pop("retry", None)
            self._senden(a.status, obj, kopf=kopf)
        except Exception as e:     # pragma: no cover - a bug in the fake
            self._senden(500, {"ok": False, "code": "intern", "meldung": repr(e)})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._body(1 << 20)
        self._senden(405, {"ok": False, "code": "methode", "meldung": "nothing can be deleted"})

    # -- BB1

    def _bb1(self, methode, body, neu_pub=None):
        c = self.c
        auth = self.headers.get("Authorization") or ""
        m = re.match(r"^BB1 ([0-9a-f-]{36}|neu):([A-Za-z0-9_-]{86})$", auth)
        zeit, nonce = self.headers.get("X-BB-Time") or "", self.headers.get("X-BB-Nonce") or ""
        if not m or not re.match(r"^[0-9]{1,12}$", zeit) or not re.match(r"^[0-9a-f]{32}$", nonce):
            raise Antwort(401, "signatur")
        if neu_pub is not None:
            if m.group(1) != "neu":
                raise Antwort(401, "signatur")
            pub, inst = neu_pub, None
        else:
            inst = c.instanzen.get(m.group(1))
            if inst is None:
                raise Antwort(401, "signatur")
            if inst["status"] == "gesperrt":
                raise Antwort(403, "instanz_gesperrt")
            pub = inst["pub"]
        if abs(int(zeit) - c.jetzt()) > 120:
            raise Antwort(401, "zeit", server_zeit=c.jetzt())
        try:
            P.bb1_pruefen(pub, c.server_id, auth, zeit, nonce, methode, self.path, body)
        except ValueError:
            raise Antwort(401, "signatur")
        if inst is not None:
            with c.sperre:
                jetzt = c.jetzt()
                for k in [k for k, t in c.nonces.items() if jetzt - t > 600]:
                    del c.nonces[k]
                if (inst["id"], nonce) in c.nonces:
                    raise Antwort(401, "nonce")
                c.nonces[(inst["id"], nonce)] = jetzt
        return inst

    # -- control plane

    def _abo(self, inst):
        a = dict(inst.get("abo") or {"status": "keins"})
        a.pop("repos_max", None)
        a["belegt_bytes"] = self.c.belegt(inst["id"])
        return a

    def _steuerung(self, methode, pfad, q, body):
        c = self.c
        if (methode, pfad) == ("GET", "/info"):
            return self._senden(200, {
                "ok": True, "server_id": c.server_id, "proto": ["1"], "server_zeit": c.jetzt(),
                "server_schluessel": [{"key_id": P.key_id(c.pub), "alg": "ed25519", "pub": P.b64u(c.pub)}],
                "grenzen": GRENZEN, "faehigkeiten": list(c.faehigkeiten),
                "daten_url": c.daten_url})
        if (methode, pfad) == ("GET", "/pakete"):
            a = {"ok": True, "stand": P.zeit_text(c.jetzt()), "pakete": c.pakete,
                 "agb": {"version": "test-1", "url": "https://example.invalid/agb"},
                 "datenschutz_url": "https://example.invalid/datenschutz",
                 "avv_url": "https://example.invalid/avv"}
            if "wiederherstellungstest" in c.faehigkeiten:
                a["wiederherstellungstest"] = {"optionen": c.test_optionen, "einwilligung": c.test_einwilligung}
            return self._senden(200, a)
        if (methode, pfad) == ("POST", "/wiederherstellung/sitzung"):
            d = self._json(body)
            code = C.wcode_normal(str(d.get("code") or ""))
            standort = self._standort(d, "lesen")
            with c.sperre:
                w = c.wcodes.get(hashlib.sha256(code.encode()).hexdigest())
                if not w or w["bis"] < c.jetzt() or w["rest"] <= 0:
                    raise Antwort(403, "code_ungueltig")
                w["rest"] -= 1
                repos = [{"repo_id": r, "name": c.repos[r]["name"],
                          "snapshots": len(c.repos[r]["snapshots"]),
                          "letzter_snapshot": max([s["umschlag"]["stand"] for s in
                                                   c.repos[r]["snapshots"].values()] or [None],
                                                  key=lambda x: x or "")}
                         for r in w["repos"]]
                if standort == "zweit" and not all(c.repos[r].get("zweit") for r in w["repos"]):
                    raise Antwort(409, "zweitstandort_fehlt")
                return self._senden(200, {
                    "ok": True, "token": c.token_neu(None, w["repos"], "lesen", standort=standort),
                    "gueltig_bis": c.jetzt() + c.token_sekunden, "zweck": "lesen", "repos": repos,
                    "standort": standort, "daten_url": c.daten_url})
        if (methode, pfad) == ("POST", "/instanz/registrieren"):
            return self._registrieren(methode, body)
        inst = self._bb1(methode, body)
        if (methode, pfad) == ("GET", "/instanz"):
            return self._senden(200, self._instanz(inst))
        if (methode, pfad) == ("POST", "/instanz/kopplung/neu"):
            if inst["status"] != "unbestaetigt":
                raise Antwort(409, "schon_gekoppelt")
            inst["kopplung"] = self._kopplung()
            return self._senden(200, {"ok": True, "kopplung": inst["kopplung"]})
        if (methode, pfad) == ("POST", "/bestellung"):
            return self._bestellung(inst, self._json(body))
        m = re.match(r"^/bestellung/([0-9a-f-]{36})$", pfad)
        if methode == "GET" and m:
            b = c.bestellungen.get(m.group(1))
            if not b or b["instanz"] != inst["id"]:
                raise Antwort(404, "bestellung_unbekannt")
            return self._senden(200, dict(self._bestell_antwort(b), abo=self._abo(inst)))
        if (methode, pfad) == ("POST", "/repo"):
            return self._repo(inst, self._json(body))
        if pfad.startswith("/wiederherstellungstest"):
            return self._e11(inst, methode, pfad, q, body)
        if (methode, pfad) == ("POST", "/sitzung"):
            return self._sitzung(inst, self._json(body))
        if (methode, pfad) == ("POST", "/bericht"):
            return self._bericht(inst, body)
        if (methode, pfad) == ("POST", "/plan") and "plan_aendern" in self.c.faehigkeiten:
            d = self._json(body)
            if not P.RE_UUID.match(str(d.get("plan_id") or "")):
                raise Antwort(400, "ungueltig", feld="plan_id")
            self.c.plan_meldungen.append(d)
            return self._senden(200, {"plan": "ok"})
        raise Antwort(404, "unbekannt")

    def _kopplung(self):
        code = "".join(CODE_ALPHABET[b % 32] for b in os.urandom(8))
        return {"code": code, "url": "https://example.invalid/biricon_backup/koppeln?c=" + code,
                "gueltig_bis": P.zeit_text(self.c.jetzt() + 600)}

    def _registrieren(self, methode, body):
        c = self.c
        d = self._json(body)
        try:
            pub = P.b64u_dec(d.get("pub") or "")
        except Exception:
            pub = b""
        if len(pub) != 32:
            raise Antwort(400, "ungueltig", feld="pub")
        for feld, muster in (("name", r"^.{1,64}$"), ("odoo_version", r"^[0-9.]{1,10}$"),
                             ("modul_version", r"^[0-9.]{1,20}$"), ("db_kennung", r"^[0-9a-f]{32}$"),
                             ("kontakt_email", r"^[^@\s]+@[^@\s]+$"), ("sprache", r"^(de|en)$")):
            if not isinstance(d.get(feld), str) or not re.match(muster, d[feld]):
                raise Antwort(400, "ungueltig", feld=feld)
        if d.get("rolle", "sichern") != "sichern":
            raise Antwort(400, "ungueltig", feld="rolle")
        self._bb1(methode, body, neu_pub=pub)
        with c.sperre:
            iid = c.nach_pub.get(pub)
            status = 200
            if iid is None:
                iid, status = P.neue_uuid(), 201
                c.nach_pub[pub] = iid
                c.instanzen[iid] = {"id": iid, "pub": pub, "status": "unbestaetigt", "kunde": None,
                                    "name": d["name"], "kopplung": self._kopplung(), "abo": None}
            inst = c.instanzen[iid]
        self._senden(status, {"ok": True, "instanz_id": iid, "status": inst["status"],
                              "server_id": c.server_id, "kopplung": inst["kopplung"]})

    def _instanz(self, inst):
        c = self.c
        return {"ok": True, "instanz_id": inst["id"], "status": inst["status"], "kunde": inst["kunde"],
                "kopplung": inst["kopplung"] if inst["status"] == "unbestaetigt" else None,
                "abo": self._abo(inst),
                "repos": [{"repo_id": r, "status": d["status"], "belegt_bytes": d["belegt"],
                           "snapshots": len(d["snapshots"]),
                           "letzter_snapshot": max([s["umschlag"]["stand"] for s in d["snapshots"].values()]
                                                   or [None], key=lambda x: x or ""),
                           "zustand": "ok", "unveraenderlich_tage": c.unveraenderlich_tage,
                           "zweitstandort": bool(d.get("zweit")),
                           **({"wiederherstellungstest": {
                               "gebucht": bool(inst.get("test")),
                               "rhythmus": "taeglich" if inst.get("test") else None,
                               "schluessel": "gueltig" if r in c.siegel else "fehlt",
                               "hinterlegt_am": None, "letzter_test": None}}
                              if "wiederherstellungstest" in c.faehigkeiten else {})}
                          for r, d in c.repos.items() if d["instanz"] == inst["id"]],
                **({"wiederherstellungstest": {
                    "runner_schluessel": {"key_id": P.key_id(c.runner_pub()), "alg": "x25519",
                                          "pub": P.b64u(c.runner_pub())},
                    "einwilligung_version": c.test_einwilligung["version"],
                    "techniker_duerfen_einsehen": True}}
                   if "wiederherstellungstest" in c.faehigkeiten else {}),
                "plaene": [], "hinweise": [],
                "bestellungen_offen": [{"bestellung_id": b["id"], "status": b["status"]}
                                       for b in c.bestellungen.values()
                                       if b["instanz"] == inst["id"] and b["status"] in
                                       ("offen", "zahlung_ausstehend")]}

    def _e11(self, inst, methode, pfad, q, body):
        """Extension E11: deposit / revoke the sealed key, series of tests, report."""
        c = self.c
        if "wiederherstellungstest" not in c.faehigkeiten:
            raise Antwort(404, "unbekannt")

        def repo(rid):
            r = c.repos.get(str(rid or ""))
            if r is None or r["instanz"] != inst["id"]:
                raise Antwort(404, "repo_unbekannt")
            return str(rid)
        if (methode, pfad) == ("POST", "/wiederherstellungstest/schluessel"):
            c.siegel_roh.append(bytes(body))
            d = self._json(body)
            rid = repo(d.get("repo_id"))
            if d.get("einwilligung") is not True or d.get("einwilligung_version") != c.test_einwilligung["version"]:
                raise Antwort(403, "einwilligung_fehlt")
            if not inst.get("test"):
                raise Antwort(402, "test_nicht_gebucht")
            v = d.get("versiegelt")
            if not isinstance(v, dict) or v.get("v") != 1 or v.get("alg") != "x25519-hkdf-sha256-aes256gcm":
                raise Antwort(400, "ungueltig", feld="versiegelt")
            for feld, laenge in (("epk", 32), ("nonce", 12)):
                try:
                    if len(P.b64u_dec(v.get(feld) or "")) != laenge:
                        raise ValueError
                except Exception:
                    raise Antwort(400, "ungueltig", feld="versiegelt." + feld)
            if v.get("runner_key_id") != P.key_id(c.runner_pub()):
                raise Antwort(409, "runner_schluessel")
            with c.sperre:
                gleich = c.siegel.get(rid) == v
                c.siegel[rid] = v
            return self._senden(200 if gleich else 201, {
                "ok": True, "repo_id": rid, "schluessel": "gueltig", "runner_key_id": v["runner_key_id"],
                "hinterlegt_am": P.zeit_text(c.jetzt())})
        if (methode, pfad) == ("POST", "/wiederherstellungstest/schluessel/widerrufen"):
            rid = repo(self._json(body).get("repo_id"))
            with c.sperre:
                da = c.siegel.pop(rid, None) is not None
            return self._senden(200, {"ok": True, "repo_id": rid, "schluessel": "fehlt", "widerrufen": da})
        if (methode, pfad) == ("GET", "/wiederherstellungstest"):
            rid = repo(q.get("repo_id"))
            return self._senden(200, {
                "ok": True, "repo_id": rid, "gebucht": bool(inst.get("test")),
                "rhythmus": "taeglich" if inst.get("test") else None,
                "schluessel": "gueltig" if rid in c.siegel else "fehlt",
                "server_schluessel": {"key_id": P.key_id(c.pub), "alg": "ed25519", "pub": P.b64u(c.pub)},
                "tests": c.tests.get(rid, [])[:int(q.get("limit") or 50)], "weiter": None})
        m = re.match(r"^/wiederherstellungstest/([0-9a-f-]{36})/pdf$", pfad)
        if methode == "GET" and m:
            eigen = {t["test_id"] for r, ts in c.tests.items() for t in ts
                     if c.repos.get(r, {}).get("instanz") == inst["id"]}
            if m.group(1) not in eigen:
                raise Antwort(404, "test_unbekannt")
            pdf = c.test_pdfs.get(m.group(1))
            if pdf is None:
                raise Antwort(404, "bericht_fehlt")
            return self._senden(200, roh=pdf, kopf={"X-BB-SHA256": hashlib.sha256(pdf).hexdigest()})
        raise Antwort(404, "unbekannt")

    def _bestell_antwort(self, b):
        return {"ok": True, "bestellung_id": b["id"], "nummer": b["nummer"], "status": b["status"],
                "betrag_netto": b["netto"], "betrag_brutto": b["brutto"], "waehrung": "EUR",
                "zahlungs_url": "https://example.invalid/pay/" + b["id"] if b["zahlweg"] == "online" else None,
                "rechnung_url": None}

    def _bestellung(self, inst, d):
        c = self.c
        if not P.RE_UUID.match(str(d.get("idempotenz") or "")):
            raise Antwort(400, "ungueltig", feld="idempotenz")
        if d.get("zahlweg") not in ("online", "rechnung"):
            raise Antwort(400, "ungueltig", feld="zahlweg")
        if d.get("agb_akzeptiert") is not True or not d.get("agb_version"):
            raise Antwort(403, "agb_fehlt")
        p = next((p for p in c.pakete if p["code"] == d.get("paket")), None)
        test = d.get("wiederherstellungstest") if "wiederherstellungstest" in c.faehigkeiten else None
        if p is None and test:      # an option ordered on its own
            o = next((o for o in c.test_optionen if o["code"] == d.get("paket")), None)
            if o is not None:
                p = dict(o, art="test_option", quota_bytes=0, ueberwachung=False, repos_max=1)
        if p is None:
            raise Antwort(404, "paket_unbekannt")
        if isinstance(test, dict) and test.get("gewuenscht"):
            if test.get("einwilligung_version") != c.test_einwilligung["version"]:
                raise Antwort(403, "einwilligung_fehlt")
            if test.get("option") and not any(o["code"] == test["option"] for o in c.test_optionen):
                raise Antwort(404, "paket_unbekannt")
            if not test.get("option") and p.get("art") != "test_option" \
                    and p.get("wiederherstellungstest", "aus") == "aus":
                raise Antwort(400, "ungueltig", feld="wiederherstellungstest.option")
        else:
            test = None
        with c.sperre:
            alt = c.idempotenz.get((inst["id"], d["idempotenz"]))
            if alt:
                return self._senden(200, self._bestell_antwort(c.bestellungen[alt]))
            if p["art"] in ("verlaengerung", "quota_plus") and inst["status"] != "aktiv":
                raise Antwort(409, "kopplung_erforderlich")
            if inst["status"] == "unbestaetigt":
                r = d.get("rechnung")
                if not isinstance(r, dict):
                    raise Antwort(400, "ungueltig", feld="rechnung")
                for feld in ("name", "strasse", "plz", "ort", "land", "email"):
                    if not r.get(feld):
                        raise Antwort(400, "ungueltig", feld="rechnung." + feld)
                if r.get("uid") and not re.match(r"^[A-Z]{2}[A-Z0-9]{2,12}$", r["uid"]):
                    raise Antwort(422, "uid_ungueltig")
            offen = [b for b in c.bestellungen.values()
                     if b["instanz"] == inst["id"] and b["status"] in ("offen", "zahlung_ausstehend")]
            if len(offen) >= 3:
                raise Antwort(409, "bestellungen_limit")
            bid = P.neue_uuid()
            cent = int(p["preis_netto"].replace(".", ""))
            brutto = cent + cent * 20 // 100
            b = {"id": bid, "instanz": inst["id"], "paket": p["code"], "zahlweg": d["zahlweg"],
                 "status": "offen", "nummer": "T%05d" % (len(c.bestellungen) + 1),
                 "netto": p["preis_netto"], "brutto": "%d.%02d" % divmod(brutto, 100),
                 "rechnung": d.get("rechnung"), "test": test}
            c.bestellungen[bid] = b
            c.idempotenz[(inst["id"], d["idempotenz"])] = bid
        self._senden(201, self._bestell_antwort(b))

    def _abo_pruefen(self, inst, schreiben=True):
        if inst["status"] == "unbestaetigt":
            raise Antwort(403, "instanz_unbestaetigt")
        abo = inst.get("abo")
        if not abo or abo["status"] == "keins":
            raise Antwort(402, "abo_fehlt")
        if schreiben and abo["status"] not in ("aktiv", "uebergang"):
            raise Antwort(402, "abo_abgelaufen")
        if not schreiben and abo["status"] == "abgelaufen":
            raise Antwort(402, "abo_abgelaufen")
        return abo

    def _repo(self, inst, d):
        c = self.c
        rid = str(d.get("repo_id") or "")
        if not P.RE_UUID.match(rid):
            raise Antwort(400, "ungueltig", feld="repo_id")
        abo = self._abo_pruefen(inst)
        with c.sperre:
            r = c.repos.get(rid)
            if r is not None:
                if r["instanz"] != inst["id"]:
                    raise Antwort(409, "repo_vergeben")
                return self._senden(200, {"ok": True, "repo_id": rid, "status": r["status"]})
            if len([1 for x in c.repos.values() if x["instanz"] == inst["id"]]) >= abo.get("repos_max", 1):
                raise Antwort(409, "repo_limit")
            c.repos[rid] = {"instanz": inst["id"], "name": str(d.get("name") or "")[:64],
                            "status": "aktiv", "chunks": {}, "objekte": {}, "refs": {},
                            "snapshots": {}, "belegt": 0}
        self._senden(201, {"ok": True, "repo_id": rid, "status": "aktiv"})

    def _standort(self, d, zweck):
        standort = d.get("standort") or "haupt"
        if standort not in ("haupt", "zweit") or (standort == "zweit" and (
                zweck != "lesen" or "zweitstandort" not in self.c.faehigkeiten)):
            raise Antwort(400, "ungueltig", feld="standort")
        return standort

    def _sitzung(self, inst, d):
        c = self.c
        zweck = d.get("zweck")
        if zweck not in ("sichern", "lesen"):
            raise Antwort(400, "ungueltig", feld="zweck")
        standort = self._standort(d, zweck)
        if inst["status"] == "unbestaetigt":
            raise Antwort(403, "instanz_unbestaetigt")
        r = c.repos.get(str(d.get("repo_id") or ""))
        if r is None or r["instanz"] != inst["id"]:
            raise Antwort(404, "repo_unbekannt")
        abo = self._abo_pruefen(inst, schreiben=(zweck == "sichern"))
        rest = abo["quota_bytes"] - c.belegt(inst["id"])
        if zweck == "sichern":
            if r["status"] != "aktiv":
                raise Antwort(409, "repo_nur_lesen")
            if rest <= 0:
                raise Antwort(507, "quota_ueberschritten")
        if standort == "zweit" and not r.get("zweit"):
            raise Antwort(409, "zweitstandort_fehlt")
        self._senden(200, {"ok": True, "token": c.token_neu(inst["id"], [d["repo_id"]], zweck,
                                                            standort=standort),
                           "gueltig_bis": c.jetzt() + c.token_sekunden,
                           "gueltig_sekunden": c.token_sekunden, "repo_id": d["repo_id"],
                           "zweck": zweck, "rest_bytes": max(0, rest), "standort": standort,
                           "daten_url": c.daten_url, "drossel": dict(c.drossel)})

    def _bericht(self, inst, body):
        c = self.c
        d = self._json(body)
        if inst["status"] == "unbestaetigt":
            raise Antwort(403, "instanz_unbestaetigt")
        for feld in ("lauf_id", "plan_id"):
            if not P.RE_UUID.match(str(d.get(feld) or "")):
                raise Antwort(400, "ungueltig", feld=feld)
        for feld, werte in (("ziel_art", ("cloud", "lokal", "sftp", "ftp", "smb")),
                            ("art", ("voll", "differenz", "pruefung")),
                            ("status", ("ok", "warnung", "fehler", "abgebrochen"))):
            if d.get(feld) not in werte:
                raise Antwort(400, "ungueltig", feld=feld)
        try:
            P.zeit_wert(d["beginn"]), P.zeit_wert(d["ende"])
            intervall = int(d["plan"]["intervall_stunden"])
        except (KeyError, TypeError, ValueError):
            raise Antwort(400, "ungueltig", feld="beginn")
        if len(d.get("protokoll") or []) > 40 or any(len(z) > 200 for z in d.get("protokoll") or []):
            raise Antwort(400, "ungueltig", feld="protokoll")
        if len(d.get("warnungen") or []) > 50:
            raise Antwort(400, "ungueltig", feld="warnungen")
        abo = inst.get("abo") or {}
        if d["ziel_art"] != "cloud" and not abo.get("ueberwachung"):
            raise Antwort(402, "ueberwachung_nicht_gebucht")
        if d.get("repo_id"):
            r = c.repos.get(d["repo_id"])
            if r is None or r["instanz"] != inst["id"]:
                raise Antwort(404, "repo_unbekannt")
        kan = P.kanonisch(d)
        with c.sperre:
            alt = c.berichte.get(d["lauf_id"])
            if alt:
                if alt[0] != kan:
                    raise Antwort(409, "lauf_konflikt")
                return self._senden(200, dict(alt[1], wiederholt=True))
            befunde = []
            if d["status"] == "fehler":
                befunde.append("pg_dump_fehler" if (d.get("db") or {}).get("pg_dump_exit") else
                               "lauf_fehlgeschlagen")
            elif d["status"] == "abgebrochen":
                if d.get("code") in WEICHE_CODES:
                    c.abbrueche[d["plan_id"]] = c.abbrueche.get(d["plan_id"], 0) + 1
                    if c.abbrueche[d["plan_id"]] >= 3:
                        befunde.append("lauf_abgebrochen")
                else:
                    befunde.append("lauf_abgebrochen")
            else:
                c.abbrueche[d["plan_id"]] = 0
            if d["status"] in ("ok", "warnung") and d["ziel_art"] == "cloud" and d.get("snapshot"):
                r = c.repos.get(d.get("repo_id") or "")
                if not r or d["snapshot"] not in r["snapshots"]:
                    befunde.append("commit_fehlt")
            fs = d.get("filestore") or {}
            if fs.get("fehlend"):
                befunde.append("filestore_fehlend")
            if fs.get("beschaedigt"):
                befunde.append("filestore_beschaedigt")
            if (d.get("pruefung") or {}).get("ergebnis") == "fehler":
                befunde.append("pruefung_fehlgeschlagen")
            rot = [b for b in befunde if b in BEFUNDE_ROT]
            bewertung = ("inkonsistent" if set(rot) & {"commit_fehlt", "pruefung_fehlgeschlagen",
                                                       "filestore_beschaedigt"}
                         else "fehlgeschlagen" if rot else "warnung" if befunde else "ok")
            naechster = (d.get("plan") or {}).get("naechster_lauf")
            bis = P.zeit_text((P.zeit_wert(naechster) if naechster else c.jetzt() + intervall * 3600)
                              + int((d.get("plan") or {}).get("toleranz_stunden") or 6) * 3600)
            antwort = {"ok": True, "wiederholt": False, "bewertung": bewertung, "befunde": befunde,
                       "naechster_bericht_bis": bis}
            c.berichte[d["lauf_id"]] = (kan, antwort)
            c.berichte_roh[d["lauf_id"]] = dict(d, _instanz=inst["id"])
        self._senden(200, antwort)

    # -- data plane

    def _daten(self, methode, pfad, q):
        c = self.c
        m = re.match(r"^/repo/([^/]+)(/.*)$", pfad)
        if not m:
            self._body(1 << 20)
            raise Antwort(404, "unbekannt")
        rid, rest = m.group(1), m.group(2)
        grenze = (GRENZEN["stapel_max_bytes"] + 1 if rest == "/chunks/stapel"
                  else GRENZEN["chunk_max_bytes"] if rest.startswith("/chunks/") and methode == "PUT"
                  else GRENZEN["refs_max_bytes"] if rest.endswith("/refs")
                  else GRENZEN["objekt_max_bytes"] if rest.startswith("/objekte/")
                  else 1 << 20 if rest == "/chunks/has" else GRENZEN["json_max_bytes"])
        body = self._body(grenze)
        t = c.token_lesen(self.headers.get("Authorization"))
        r = c.repos.get(rid)
        if r is None or rid not in t["r"]:
            raise Antwort(404, "repo_unbekannt")
        with c.sperre:
            art = rest.split("/")[1]
            c.gezaehlt[methode + " " + art] = c.gezaehlt.get(methode + " " + art, 0) + 1
            if c.ausgelastet > 0:
                c.ausgelastet -= 1
                raise Antwort(429, "ausgelastet", retry=1)
            if c.stoerung > 0:
                c.stoerung -= 1
                raise Antwort(503, "speicher_nicht_verfuegbar", retry=1)
        schreibt = methode in ("PUT",) or rest.endswith("/commit") or rest == "/chunks/stapel"
        if schreibt and t["z"] != "sichern":
            raise Antwort(403, "zweck")
        inst = c.instanzen.get(t["i"]) if t["i"] else None
        haupt = r
        if t.get("s") == "zweit":       # E8.3: this session reads the second site only
            r = dict(haupt, **haupt["zweit"])

        if (methode, rest) == ("GET", "/status"):       # E8.1
            if "repo_status" not in c.faehigkeiten:
                raise Antwort(404, "nicht_gefunden")
            z = haupt.get("zweit")
            juengster = max([s.get("unveraenderlich_bis") or "" for s in haupt["snapshots"].values()]
                            or [""]) or None
            return self._senden(200, {
                "ok": True, "repo_id": rid, "status": haupt["status"], "belegt_bytes": haupt["belegt"],
                "snapshots": len(r["snapshots"]),
                "unveraenderlich": {"tage": c.unveraenderlich_tage, "juengster_bis": juengster},
                "zweitstandort": {
                    "vorhanden": bool(z), "zustand": ("ok" if z and len(z["snapshots"]) == len(
                        haupt["snapshots"]) else "rueckstand" if z else "unbekannt"),
                    "abgeglichen": z["abgeglichen"] if z else None,
                    "rueckstand_snapshots": len(haupt["snapshots"]) - len(z["snapshots"]) if z else 0,
                    "snapshots": len(z["snapshots"]) if z else 0},
                "standort": t.get("s") or "haupt"})
        if (methode, rest) == ("POST", "/chunks/stapel"):      # E2
            if "stapel_upload" not in c.faehigkeiten:
                raise Antwort(404, "nicht_gefunden")
            if len(body) > GRENZEN["stapel_max_bytes"]:
                raise Antwort(413, "zu_gross")
            saetze, ort = [], 0
            while ort < len(body):
                kopf = body[ort:ort + 36]
                n = int.from_bytes(kopf[32:36], "big") if len(kopf) == 36 else 0
                blob = body[ort + 36:ort + 36 + n]
                if len(kopf) < 36 or n == 0 or n > GRENZEN["chunk_max_bytes"] or len(blob) != n:
                    raise Antwort(400, "stapel_ungueltig")
                saetze.append((kopf[:32].hex(), blob))
                ort += 36 + n
            if len(saetze) > GRENZEN["stapel_max_chunks"] or len({i for i, _b in saetze}) != len(saetze):
                raise Antwort(400, "stapel_ungueltig")
            quota = (inst.get("abo") or {}).get("quota_bytes", 0) if inst else 0
            ergebnis = []
            with c.sperre:
                for cid, blob in saetze:
                    if len(blob) < 65 or blob[:4] != b"BBC1" or blob[4] not in (0, 1, 2):
                        ergebnis.append({"id": cid, "code": "chunk_ungueltig"})
                    elif hashlib.sha256(blob[:-32]).digest() != blob[-32:]:
                        ergebnis.append({"id": cid, "code": "pruefsumme"})
                    elif cid in r["chunks"]:
                        ergebnis.append({"id": cid, "neu": False})
                    elif c.belegt(r["instanz"]) + len(blob) > quota:
                        ergebnis.append({"id": cid, "code": "quota_ueberschritten"})
                    else:
                        r["chunks"][cid] = blob
                        r["belegt"] += len(blob)
                        ergebnis.append({"id": cid, "neu": True})
            return self._senden(200, {
                "ok": True, "neu": sum(1 for e in ergebnis if e.get("neu")),
                "vorhanden": sum(1 for e in ergebnis if e.get("neu") is False),
                "fehler": sum(1 for e in ergebnis if e.get("code")), "ergebnis": ergebnis})

        # chunks
        if (methode, rest) == ("POST", "/chunks/has"):
            ids = self._json(body).get("ids")
            if not isinstance(ids, list) or any(not isinstance(i, str) or not P.RE_CHUNK.match(i)
                                                for i in ids):
                raise Antwort(400, "ungueltig", feld="ids")
            if len(ids) > GRENZEN["has_max"]:
                raise Antwort(413, "zu_gross")
            return self._senden(200, {"ok": True, "fehlen": [i for i in ids if i not in r["chunks"]]})
        m = re.match(r"^/chunks/([0-9a-f]{64})$", rest)
        if m and methode == "PUT":
            if len(body) < 65 or body[:4] != b"BBC1" or body[4] not in (0, 1, 2):
                raise Antwort(400, "chunk_ungueltig")
            if hashlib.sha256(body[:-32]).digest() != body[-32:]:
                raise Antwort(400, "pruefsumme")
            with c.sperre:
                if m.group(1) in r["chunks"]:
                    return self._senden(200, {"ok": True, "neu": False})
                quota = (inst.get("abo") or {}).get("quota_bytes", 0) if inst else 0
                if c.belegt(r["instanz"]) + len(body) > quota:
                    raise Antwort(507, "quota_ueberschritten")
                r["chunks"][m.group(1)] = body
                r["belegt"] += len(body)
            return self._senden(201, {"ok": True, "neu": True})
        if m and methode == "GET":
            if m.group(1) not in r["chunks"]:
                raise Antwort(404, "chunk_unbekannt")
            return self._senden(200, roh=r["chunks"][m.group(1)])
        if rest.startswith("/chunks/"):
            raise Antwort(400, "chunk_ungueltig")

        # small objects
        if (methode, rest) == ("GET", "/objekte/keys"):
            return self._senden(200, {"ok": True, "faecher": sorted(
                k[5:] for k in r["objekte"] if k.startswith("keys/"))})
        m = re.match(r"^/objekte/(config|keys/[a-z0-9-]{1,32})$", rest)
        if m and methode == "PUT":
            try:
                json.loads(body)
            except ValueError:
                raise Antwort(400, "ungueltig", feld="body")
            with c.sperre:
                alt = r["objekte"].get(m.group(1))
                if alt is not None:
                    if alt == body:
                        return self._senden(200, {"ok": True})
                    raise Antwort(409, "existiert")
                r["objekte"][m.group(1)] = body
            return self._senden(201, {"ok": True})
        if m and methode == "GET":
            if m.group(1) not in r["objekte"]:
                raise Antwort(404, "objekt_unbekannt")
            return self._senden(200, roh=r["objekte"][m.group(1)])

        # snapshots
        if (methode, rest) == ("GET", "/snapshots"):
            liste = sorted(r["snapshots"].values(), key=lambda s: s["umschlag"]["stand"], reverse=True)
            if q.get("bis"):
                liste = [s for s in liste if s["umschlag"]["stand"] < q["bis"]]
            if q.get("seit"):
                liste = [s for s in liste if s["umschlag"]["stand"] >= q["seit"]]
            limit = max(1, min(500, int(q.get("limit") or 500)))
            seite = liste[:limit]
            return self._senden(200, {"ok": True, "snapshots": [self._kurz(s) for s in seite],
                                      "weiter": seite[-1]["umschlag"]["stand"] if len(liste) > limit else None})
        if (methode, rest) == ("GET", "/snapshots/stand"):
            passend = sorted([s for s in r["snapshots"].values()
                              if s["umschlag"]["stand"] <= (q.get("datum") or "")],
                             key=lambda s: s["umschlag"]["stand"])
            if not passend:
                raise Antwort(404, "kein_snapshot")
            return self._senden(200, self._lang(passend[-1]))
        m = re.match(r"^/snapshots/([0-9]{8}T[0-9]{6}Z-[0-9a-f]{8})(/refs|/commit)?$", rest)
        if not m:
            raise Antwort(404, "unbekannt")
        sid, teil = m.group(1), m.group(2)
        if teil == "/refs" and methode == "PUT":
            if sid in r["snapshots"]:
                raise Antwort(409, "snapshot_existiert")
            if not body or not P.refs_ok(body):
                raise Antwort(400, "refs_ungueltig")
            r["refs"][sid] = body
            return self._senden(200, {"ok": True, "anzahl": len(body) // 32,
                                      "sha256": hashlib.sha256(body).hexdigest()})
        if teil == "/refs" and methode == "GET":
            if sid not in r["refs"]:
                raise Antwort(404, "kein_snapshot")
            return self._senden(200, roh=r["refs"][sid])
        if teil == "/commit" and methode == "POST":
            return self._commit(r, rid, sid, t, inst, self._json(body))
        if teil is None and methode == "GET":
            if sid not in r["snapshots"]:
                raise Antwort(404, "kein_snapshot")
            return self._senden(200, self._lang(r["snapshots"][sid]))
        raise Antwort(404, "unbekannt")

    def _kurz(self, s):
        u = s["umschlag"]
        return {"snapshot": u["snapshot"], "stand": u["stand"], "empfangen": s["empfangen"],
                "art": u["art"], "bytes_logisch": u["bytes_logisch"], "bytes_neu": s["bytes_neu"],
                "refs_anzahl": u["refs_anzahl"], "status": "aktiv", "halten_bis": None, "geprueft": None,
                "unveraenderlich_bis": s.get("unveraenderlich_bis")}

    def _lang(self, s):
        return {"ok": True, "umschlag": s["umschlag"], "signatur": s["signatur"],
                "quittung": s["quittung"], "status": "aktiv"}

    def _commit(self, r, rid, sid, t, inst, d):
        c = self.c
        u, sig = d.get("umschlag"), d.get("signatur")
        if not P.umschlag_form_ok(u) or not isinstance(sig, str) or u["repo"] != rid \
                or u["snapshot"] != sid or u["instanz"] != t["i"]:
            raise Antwort(400, "umschlag_ungueltig")
        if inst is None or u["key_id"] != P.key_id(inst["pub"]):
            raise Antwort(401, "signatur")
        try:
            ok = P.umschlag_pruefen(inst["pub"], u, sig)
        except Exception:
            ok = False
        if not ok:
            raise Antwort(401, "signatur")
        with c.sperre:
            alt = r["snapshots"].get(sid)
            if alt is not None:
                if alt["umschlag"] == u:
                    return self._senden(200, self._commit_antwort(r, alt))
                raise Antwort(409, "snapshot_existiert")
            refs = r["refs"].get(sid)
            if refs is None:
                raise Antwort(409, "refs_fehlen")
            if hashlib.sha256(refs).hexdigest() != u["refs_sha256"] or len(refs) // 32 != u["refs_anzahl"]:
                raise Antwort(409, "refs_abweichend")
            if not P.refs_enthaelt(refs, u["manifest"]):
                raise Antwort(409, "refs_abweichend")
            if P.zeit_wert(u["stand"]) > c.jetzt() + 86400:
                raise Antwort(422, "stand_ungueltig")
            fehlen = [x for x in P.refs_liste(refs) if x not in r["chunks"]]
            if fehlen:
                raise Antwort(409, "chunks_fehlen", fehlen=fehlen[:1000], fehlen_anzahl=len(fehlen))
            quota = (inst.get("abo") or {}).get("quota_bytes", 0)
            if c.belegt(r["instanz"]) > quota:
                raise Antwort(507, "quota_ueberschritten")
            empfangen = P.zeit_text(c.jetzt())
            daten = {"v": 1, "server_id": c.server_id, "key_id": P.key_id(c.pub), "repo": rid,
                     "snapshot": sid, "manifest": u["manifest"], "refs_sha256": u["refs_sha256"],
                     "refs_anzahl": u["refs_anzahl"], "empfangen": empfangen}
            s = {"umschlag": u, "signatur": sig, "empfangen": empfangen, "bytes_neu": 0,
                 "unveraenderlich_bis": (P.zeit_text(c.jetzt() + 86400 * c.unveraenderlich_tage)
                                         if c.unveraenderlich_tage else None),
                 "quittung": {"daten": daten, "signatur": P.quittung_signieren(c.seed, daten)}}
            r["snapshots"][sid] = s
        self._senden(201, self._commit_antwort(r, s))

    def _commit_antwort(self, r, s):
        return {"ok": True, "snapshot": s["umschlag"]["snapshot"], "empfangen": s["empfangen"],
                "bytes_neu": s["bytes_neu"], "belegt_bytes": r["belegt"], "quittung": s["quittung"]}


if __name__ == "__main__":     # manual use: python fake_cloud.py [port]
    srv = FakeCloud().start(int(sys.argv[1]) if len(sys.argv) > 1 else 0)
    print(srv.url, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.stop()
