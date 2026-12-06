# SPDX-License-Identifier: AGPL-3.0-or-later
"""Client against the stand-in server (protocol §11): mandatory sequence,
negative cases, retry rules. No Odoo, no network beyond 127.0.0.1."""
import hashlib
import http.client
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import warnings

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from lib import bb_crypto as C, bb_proto as P, bb_repo as R, bb_lauf as L, bb_restore
    from lib.ziele.cloud import CloudClient, CloudZiel
    from lib.ziele.base import chunk_name
    from fake_cloud import FakeCloud
    from test_lib_format import ID6, ID7, KT, MK, REPO, SEED, V6, V7
else:
    from ..lib import bb_crypto as C, bb_proto as P, bb_repo as R, bb_lauf as L, bb_restore
    from ..lib.ziele.cloud import CloudClient, CloudZiel
    from ..lib.ziele.base import chunk_name
    from .fake_cloud import FakeCloud
    from .test_lib_format import ID6, ID7, KT, MK, REPO, SEED, V6, V7

RECHNUNG = {"firma": "Example Ltd", "name": "A. Example", "strasse": "Street 1", "plz": "1010",
            "ort": "Vienna", "land": "AT", "uid": "ATU12345678", "email": "admin@example.com",
            "telefon": ""}


def kein_warten(_s):
    pass


class CloudFall(unittest.TestCase):

    def setUp(self):
        self.srv = FakeCloud().start()
        self.addCleanup(self.srv.stop)
        self.client = CloudClient(self.srv.url, seed=SEED, warten=kein_warten)
        self.addCleanup(self.client.schliessen)
        warnings.simplefilter("ignore", ResourceWarning)    # keep-alive sockets of worker threads

    def roh(self, methode, pfad, body=b"", kopf=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=10)
        try:
            c.request(methode, P.API + pfad, body=body or None, headers=kopf or {})
            r = c.getresponse()
            daten = r.read()
            try:
                return r.status, json.loads(daten)
            except ValueError:
                return r.status, daten
        finally:
            c.close()

    def bereit(self, paket="test-10", repo_id=REPO):
        """Register, order, activate, create the repository."""
        c = self.client
        c.info()
        c.registrieren("Test instance", "19.0", "00112233445566778899aabbccddeeff", "admin@example.com")
        b = c.bestellung({"idempotenz": P.neue_uuid(), "paket": paket, "zahlweg": "rechnung",
                          "rechnung": RECHNUNG, "agb_version": "test-1", "agb_akzeptiert": True})
        self.srv.freischalten(b["bestellung_id"])
        c.repo_anlegen(repo_id, "main")
        return c

    def token(self, zweck="sichern", repo_id=REPO):
        return self.client.sitzung(repo_id, zweck)["token"]


class TestPflichtablauf(CloudFall):

    def test_ablauf_paragraph_11(self):
        c = self.client
        info = c.info()                                               # /info
        self.assertEqual(info["server_id"], "bbs-test-0001")
        r = c.registrieren("Testfirma", "19.0", "00112233445566778899aabbccddeeff", "admin@example.com")
        self.assertEqual((r["_status"], r["status"]), (201, "unbestaetigt"))
        self.assertRegex(r["kopplung"]["code"], r"^[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{8}$")
        r2 = c.registrieren("Testfirma", "19.0", "00112233445566778899aabbccddeeff", "admin@example.com")
        self.assertEqual((r2["_status"], r2["instanz_id"]), (200, r["instanz_id"]))     # idempotent
        self.assertIsNone(c.instanz()["kunde"])
        self.srv.koppeln(c.instanz_id)                                # coupling set directly
        self.assertEqual(c.instanz()["status"], "aktiv")
        pakete = c.pakete("de", "AT")                                 # /pakete
        self.assertTrue(any(p["code"] == "test-10" for p in pakete["pakete"]))
        idem = P.neue_uuid()
        best = {"idempotenz": idem, "paket": "test-10", "zahlweg": "online",
                "agb_version": pakete["agb"]["version"], "agb_akzeptiert": True}
        b = c.bestellung(best)                                        # order
        self.assertEqual((b["_status"], b["status"]), (201, "offen"))
        self.assertTrue(b["zahlungs_url"])
        self.assertEqual(c.bestellung(best)["bestellung_id"], b["bestellung_id"])
        self.assertEqual(c.instanz()["abo"]["status"], "keins")
        with self.assertRaises(P.ServerFehler) as f:
            c.repo_anlegen(REPO, "main")
        self.assertEqual((f.exception.status, f.exception.server_code), (402, "abo_fehlt"))
        self.srv.freischalten(b["bestellung_id"])                     # activation set directly
        self.assertEqual(c.bestellung_status(b["bestellung_id"])["status"], "freigeschaltet")
        self.assertEqual(c.repo_anlegen(REPO, "main")["_status"], 201)    # /repo
        self.assertEqual(c.repo_anlegen(REPO, "main")["_status"], 200)

        ziel = CloudZiel(self.srv.url, REPO, client=c, warten=kein_warten).oeffnen()   # /sitzung
        wk = bytes(range(0x40, 0x60))
        repo = R.Repo.anlegen(ziel, REPO, MK, "00112233445566778899aabbccddeeff", "keine", wk)
        self.assertEqual(ziel.faecher(), ["wiederherstellung"])       # config + key slot written
        self.assertEqual(json.loads(ziel.get("config"))["repo"], REPO)
        namen = [chunk_name(ID6), chunk_name(ID7)]
        self.assertEqual(ziel.exists_many(namen), set())              # has
        s = repo.schluessel
        self.assertTrue(ziel.put(chunk_name(ID6), s.blob(KT, "keine")[1]))    # PUT
        self.assertFalse(ziel.put(chunk_name(ID6), s.blob(KT, "keine")[1]))
        self.assertTrue(ziel.put(chunk_name(ID7), s.blob(b"", "keine")[1]))
        self.assertEqual(ziel.exists_many(namen), set(namen))
        refs = P.refs_bytes([ID6, ID7])                               # reference list
        sid, stand = "20261205T020000Z-3f9a1c2b", "2026-12-05T02:00:00Z"
        u = P.umschlag(REPO, sid, stand, "voll", None, ID6, hashlib.sha256(refs).hexdigest(), 2, 84,
                       c.instanz_id, P.key_id(P.pub_roh(SEED)))
        sig = P.umschlag_signieren(SEED, u)
        q = ziel.snapshot_abschliessen(sid, refs, u, sig)             # commit with receipt
        self.assertTrue(P.quittung_pruefen(info["server_schluessel"], q))
        self.assertEqual(q["daten"]["refs_sha256"], u["refs_sha256"])
        self.assertEqual(ziel.snapshot_abschliessen(sid, refs, u, sig), q)   # repeat: same receipt
        bericht = {"lauf_id": P.neue_uuid(), "plan_id": P.neue_uuid(), "plan_name": "daily",
                   "repo_id": REPO, "ziel_art": "cloud", "art": "voll", "status": "ok", "code": None,
                   "beginn": "2026-12-05T02:00:00Z", "ende": "2026-12-05T02:05:00Z", "dauer_s": 300,
                   "snapshot": sid, "stand": stand, "plan": {"intervall_stunden": 24}}
        a = c.bericht(bericht)                                        # /bericht
        self.assertEqual((a["bewertung"], a["wiederholt"], a["befunde"]), ("ok", False, []))
        self.assertTrue(c.bericht(bericht)["wiederholt"])
        with self.assertRaises(P.ServerFehler) as f:
            c.bericht(dict(bericht, dauer_s=301))
        self.assertEqual((f.exception.status, f.exception.server_code), (409, "lauf_konflikt"))
        liste = ziel.snapshot_liste()                                 # list
        self.assertEqual([x["snapshot"] for x in liste], [sid])
        self.assertEqual(ziel.snapshot_zum_datum("2026-12-06T00:00:00Z")["umschlag"], u)   # stand
        with self.assertRaises(P.NichtGefunden):
            ziel.snapshot_zum_datum("2026-12-01T00:00:00Z")
        lesen = CloudZiel(self.srv.url, REPO, client=c, zweck="lesen", warten=kein_warten).oeffnen()
        repo2 = R.Repo.oeffnen(lesen, geheimnis=C.wk_text(wk))        # read session, key from slot
        self.assertEqual(repo2.chunk_lesen(ID6), KT)                  # GET + compare
        self.assertEqual(repo2.chunk_lesen(ID7), b"")
        self.assertEqual(repo2.refs(sid), refs)
        self.assertEqual(repo2.snapshot(sid)["signatur"], sig)
        with self.assertRaises(P.ServerFehler) as f:                  # read token must not write
            lesen.put(chunk_name("ab" * 32), s.blob(b"x", "keine")[1])
        self.assertEqual((f.exception.status, f.exception.server_code), (403, "zweck"))
        inst = c.instanz()
        self.assertEqual(inst["repos"][0]["snapshots"], 1)
        self.assertEqual(inst["abo"]["belegt_bytes"], 149 + 65)


class TestNegativ(CloudFall):

    def test_v9_chunks(self):
        self.bereit()
        t = {"Authorization": "Bearer " + self.token()}
        b6, b7 = bytes.fromhex(V6), bytes.fromhex(V7)
        self.assertEqual(self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, ID6), b6, t)[0], 201)
        st, a = self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, ID6), b6, t)
        self.assertEqual((st, a["neu"]), (200, False))
        kaputt = b6[:-1] + bytes([b6[-1] ^ 1])
        st, a = self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, "aa" * 32), kaputt, t)
        self.assertEqual((st, a["code"]), (400, "pruefsumme"))
        alg3 = bytearray(b6)
        alg3[4] = 3
        alg3[-32:] = hashlib.sha256(bytes(alg3[:-32])).digest()
        st, a = self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, "aa" * 32), bytes(alg3), t)
        self.assertEqual((st, a["code"]), (400, "chunk_ungueltig"))
        st, a = self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, "aa" * 32), bytes(64), t)
        self.assertEqual((st, a["code"]), (400, "chunk_ungueltig"))
        self.assertEqual(self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, ID7), b6, t)[0], 201)
        st, a = self.roh("GET", "/repo/%s/chunks/%s" % (REPO, "bb" * 32), b"", t)
        self.assertEqual((st, a["code"]), (404, "chunk_unbekannt"))
        st, _a = self.roh("DELETE", "/repo/%s/chunks/%s" % (REPO, ID6), b"", t)
        self.assertEqual(st, 405)       # nothing can be deleted
        self.assertEqual(self.roh("GET", "/repo/%s/chunks/%s" % (REPO, ID6), b"", t), (200, b6))

    def _commit_vorbereiten(self, mit_v7=True):
        c = self.bereit()
        t = {"Authorization": "Bearer " + self.token()}
        self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, ID6), bytes.fromhex(V6), t)
        if mit_v7:
            self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, ID7), bytes.fromhex(V7), t)
        refs = P.refs_bytes([ID6, ID7])
        sid = "20261205T020000Z-3f9a1c2b"
        u = P.umschlag(REPO, sid, "2026-12-05T02:00:00Z", "differenz", "20261204T020000Z-77aa0b1c",
                       ID6, hashlib.sha256(refs).hexdigest(), 2, 84, c.instanz_id,
                       P.key_id(P.pub_roh(SEED)))
        return t, sid, refs, u

    def _commit(self, t, sid, u, sig=None):
        body = P.kanonisch({"umschlag": u, "signatur": sig or P.umschlag_signieren(SEED, u)})
        return self.roh("POST", "/repo/%s/snapshots/%s/commit" % (REPO, sid), body, t)

    def test_v10_commit_tabelle(self):
        t, sid, refs, u = self._commit_vorbereiten(mit_v7=False)
        basis = "/repo/%s/snapshots/%s" % (REPO, sid)
        # reference list missing
        self.assertEqual(self._commit(t, sid, u)[1]["code"], "refs_fehlen")
        # wrong order
        st, a = self.roh("PUT", basis + "/refs", bytes.fromhex(ID6 + ID7), t)
        self.assertEqual((st, a["code"]), (400, "refs_ungueltig"))
        st, a = self.roh("PUT", basis + "/refs", refs, t)
        self.assertEqual((st, a["anzahl"], a["sha256"]), (200, 2, u["refs_sha256"]))
        # form of the envelope
        for kaputt in (dict(u, v=2), dict(u, repo=P.neue_uuid()), dict(u, snapshot="20261205T020000Z-00000000"),
                       dict(u, instanz=P.neue_uuid()), {k: v for k, v in u.items() if k != "manifest"}):
            st, a = self._commit(t, sid, kaputt)
            self.assertEqual((st, a["code"]), (400, "umschlag_ungueltig"), kaputt)
        # one character changed -> signature
        st, a = self._commit(t, sid, dict(u, bytes_logisch=85), P.umschlag_signieren(SEED, u))
        self.assertEqual((st, a["code"]), (401, "signatur"))
        st, a = self._commit(t, sid, dict(u, key_id="0" * 16))
        self.assertEqual((st, a["code"]), (401, "signatur"))
        # refs differ
        st, a = self._commit(t, sid, dict(u, refs_anzahl=3))
        self.assertEqual((st, a["code"]), (409, "refs_abweichend"))
        st, a = self._commit(t, sid, dict(u, refs_sha256="00" * 32))
        self.assertEqual((st, a["code"]), (409, "refs_abweichend"))
        st, a = self._commit(t, sid, dict(u, manifest="cc" * 32))       # manifest not in list
        self.assertEqual((st, a["code"]), (409, "refs_abweichend"))
        # state in the future
        st, a = self._commit(t, sid, dict(u, stand=P.zeit_text(time.time() + 3 * 86400)))
        self.assertEqual((st, a["code"]), (422, "stand_ungueltig"))
        # chunk V7 missing
        st, a = self._commit(t, sid, u)
        self.assertEqual((st, a["code"], a["fehlen"], a["fehlen_anzahl"]), (409, "chunks_fehlen", [ID7], 1))
        self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, ID7), bytes.fromhex(V7), t)
        st, a = self._commit(t, sid, u)
        self.assertEqual(st, 201)
        self.assertEqual(self._commit(t, sid, u), (200, a))             # repeat: same receipt
        st, a2 = self._commit(t, sid, dict(u, art="voll"))
        self.assertEqual((st, a2["code"]), (409, "snapshot_existiert"))
        st, a2 = self.roh("PUT", basis + "/refs", refs, t)
        self.assertEqual((st, a2["code"]), (409, "snapshot_existiert"))

    def test_quota_beim_commit_und_upload(self):
        self.bereit(paket="test-klein")
        ziel = CloudZiel(self.srv.url, REPO, client=self.client, warten=kein_warten).oeffnen()
        s = C.Schluessel(MK, REPO)
        cid, blob = s.blob(os.urandom(700000), "keine")
        self.assertTrue(ziel.put(chunk_name(cid), blob))
        cid2, blob2 = s.blob(os.urandom(700000), "keine")
        with self.assertRaises(P.ServerFehler) as f:
            ziel.put(chunk_name(cid2), blob2)
        self.assertEqual((f.exception.status, f.exception.code), (507, "quota_ueberschritten"))

    def test_token(self):
        c = self.bereit()
        andere = P.neue_uuid()
        c.repo_anlegen(andere, "second")
        t_lesen = {"Authorization": "Bearer " + self.token("lesen")}
        t = {"Authorization": "Bearer " + self.token()}
        b6 = bytes.fromhex(V6)
        # wrong purpose
        st, a = self.roh("PUT", "/repo/%s/chunks/%s" % (REPO, ID6), b6, t_lesen)
        self.assertEqual((st, a["code"]), (403, "zweck"))
        st, a = self.roh("PUT", "/repo/%s/objekte/config" % REPO, b"{}", t_lesen)
        self.assertEqual((st, a["code"]), (403, "zweck"))
        st, a = self.roh("POST", "/repo/%s/chunks/has" % REPO, b'{"ids":[]}', t_lesen)
        self.assertEqual(st, 200)
        # token of another repository: same answer as "does not exist"
        st1, a1 = self.roh("GET", "/repo/%s/chunks/%s" % (andere, ID6), b"", t)
        st2, a2 = self.roh("GET", "/repo/%s/chunks/%s" % (P.neue_uuid(), ID6), b"", t)
        self.assertEqual((st1, a1["code"]), (404, "repo_unbekannt"))
        self.assertEqual((st1, a1), (st2, a2))
        # forged and garbage tokens
        teile = t["Authorization"].split(".")
        st, a = self.roh("GET", "/repo/%s/snapshots" % REPO, b"", {"Authorization": teile[0] + ".AAAA"})
        self.assertEqual((st, a["code"]), (401, "token_ungueltig"))
        st, a = self.roh("GET", "/repo/%s/snapshots" % REPO)
        self.assertEqual((st, a["code"]), (401, "token_ungueltig"))
        # expired
        alt = {"Authorization": "Bearer " + self.srv.token_neu(c.instanz_id, [REPO], "sichern", -5)}
        st, a = self.roh("GET", "/repo/%s/snapshots" % REPO, b"", alt)
        self.assertEqual((st, a["code"]), (401, "token_abgelaufen"))

    def test_token_wird_erneuert(self):
        c = self.bereit()
        ziel = CloudZiel(self.srv.url, REPO, client=c, warten=kein_warten).oeffnen()
        ziel._token = self.srv.token_neu(c.instanz_id, [REPO], "sichern", -5)   # expired on the server
        self.assertEqual(ziel.exists_many([chunk_name(ID6)]), set())            # renewed once, works
        geholt = []
        echt = c.sitzung
        c.sitzung = lambda *a: geholt.append(a) or echt(*a)
        ziel.exists_many([chunk_name(ID6)])
        self.assertEqual(geholt, [])                                            # still valid: reused
        ziel._bis = time.time() + 100                                           # < 300 s left
        ziel.exists_many([chunk_name(ID6)])
        self.assertEqual(geholt, [(REPO, "sichern")])

    def test_bb1_reihenfolge(self):
        c = self.bereit()
        pfad = P.API + "/instanz"

        def anfrage(seed=SEED, inst=None, zeit=None, nonce=None, kopf_aendern=None):
            k = P.bb1_kopf(seed, inst or c.instanz_id, "bbs-test-0001", "GET", pfad, b"",
                           zeit=zeit, nonce=nonce)
            if kopf_aendern:
                k.update(kopf_aendern)
            return self.roh("GET", "/instanz", b"", k)
        self.assertEqual(anfrage()[0], 200)
        # form
        self.assertEqual(anfrage(kopf_aendern={"X-BB-Nonce": "kurz"})[1]["code"], "signatur")
        self.assertEqual(self.roh("GET", "/instanz")[1]["code"], "signatur")
        # unknown instance: indistinguishable from a bad signature
        st, a = anfrage(inst=P.neue_uuid())
        self.assertEqual((st, a["code"]), (401, "signatur"))
        # time outside the window, with the server time in the answer
        st, a = anfrage(zeit=int(time.time()) - 500)
        self.assertEqual((st, a["code"]), (401, "zeit"))
        self.assertAlmostEqual(a["server_zeit"], time.time(), delta=5)
        # wrong key
        st, a = anfrage(seed=bytes(32))
        self.assertEqual((st, a["code"]), (401, "signatur"))
        # nonce twice; a nonce of a request with a bad signature is not stored
        n = os.urandom(16).hex()
        self.assertEqual(anfrage(seed=bytes(32), nonce=n)[1]["code"], "signatur")
        self.assertEqual(anfrage(nonce=n)[0], 200)
        st, a = anfrage(nonce=n)
        self.assertEqual((st, a["code"]), (401, "nonce"))
        # blocked instance comes before time and signature
        self.srv.sperren(c.instanz_id)
        st, a = anfrage(zeit=1)
        self.assertEqual((st, a["code"]), (403, "instanz_gesperrt"))

    def test_uhr_wird_einmal_korrigiert(self):
        c = self.bereit()
        self.srv.zeit_versatz = 900
        self.assertEqual(c.instanz()["status"], "aktiv")
        self.assertAlmostEqual(c.versatz, 900, delta=3)

    def test_bestellung_fehler(self):
        c = self.client
        c.info()
        c.registrieren("X", "19.0", "00112233445566778899aabbccddeeff", "admin@example.com")
        basis = {"idempotenz": P.neue_uuid(), "paket": "test-10", "zahlweg": "online",
                 "rechnung": RECHNUNG, "agb_version": "test-1", "agb_akzeptiert": True}

        def fehler(**aenderung):
            with self.assertRaises(P.ServerFehler) as f:
                c.bestellung(dict(basis, **aenderung))
            return f.exception.status, f.exception.server_code
        self.assertEqual(fehler(agb_akzeptiert=False), (403, "agb_fehlt"))
        self.assertEqual(fehler(paket="gibt-es-nicht"), (404, "paket_unbekannt"))
        self.assertEqual(fehler(paket="test-plus"), (409, "kopplung_erforderlich"))
        self.assertEqual(fehler(rechnung=None), (400, "ungueltig"))
        self.assertEqual(fehler(rechnung=dict(RECHNUNG, uid="xx")), (422, "uid_ungueltig"))
        self.assertEqual(fehler(zahlweg="bar"), (400, "ungueltig"))
        for _i in range(3):
            c.bestellung(dict(basis, idempotenz=P.neue_uuid()))
        self.assertEqual(fehler(idempotenz=P.neue_uuid()), (409, "bestellungen_limit"))
        with self.assertRaises(P.ServerFehler) as f:
            c.bestellung_status(P.neue_uuid())
        self.assertEqual(f.exception.server_code, "bestellung_unbekannt")
        with self.assertRaises(P.ServerFehler) as f:       # still unconfirmed: no session
            c.sitzung(REPO, "sichern")
        self.assertEqual((f.exception.status, f.exception.server_code), (403, "instanz_unbestaetigt"))

    def test_fremdes_repo_und_abo(self):
        c = self.bereit()
        fremd = CloudClient(self.srv.url, seed=bytes(range(1, 33)), warten=kein_warten)
        fremd.info()
        fremd.registrieren("Other", "19.0", "ffeeddccbbaa99887766554433221100", "other@example.com")
        b = fremd.bestellung({"idempotenz": P.neue_uuid(), "paket": "test-10", "zahlweg": "rechnung",
                              "rechnung": RECHNUNG, "agb_version": "test-1", "agb_akzeptiert": True})
        with self.assertRaises(P.ServerFehler) as f:       # other instance cannot see the order
            c.bestellung_status(b["bestellung_id"])
        self.assertEqual(f.exception.server_code, "bestellung_unbekannt")
        self.srv.freischalten(b["bestellung_id"])
        with self.assertRaises(P.ServerFehler) as f:
            fremd.repo_anlegen(REPO, "steal")
        self.assertEqual((f.exception.status, f.exception.server_code), (409, "repo_vergeben"))
        with self.assertRaises(P.ServerFehler) as f:
            fremd.sitzung(REPO, "lesen")
        self.assertEqual((f.exception.status, f.exception.server_code), (404, "repo_unbekannt"))
        # grace period: reading works, writing does not
        self.srv.abo_setzen(c.instanz_id, "karenz")
        self.assertEqual(c.sitzung(REPO, "lesen")["zweck"], "lesen")
        with self.assertRaises(P.ServerFehler) as f:
            c.sitzung(REPO, "sichern")
        self.assertEqual((f.exception.status, f.exception.server_code, f.exception.code),
                         (402, "abo_abgelaufen", "abo_abgelaufen"))

    def test_objekte_einmal_schreibbar(self):
        self.bereit()
        ziel = CloudZiel(self.srv.url, REPO, client=self.client, warten=kein_warten).oeffnen()
        self.assertTrue(ziel.put("config", b'{"a":1}'))
        self.assertFalse(ziel.put("config", b'{"a":1}'))
        with self.assertRaises(P.Endgueltig):
            ziel.put("config", b'{"a":2}')
        with self.assertRaises(P.NichtGefunden):
            ziel.get("keys/gibt-es-nicht")
        with self.assertRaises(P.NichtErlaubt):
            ziel.delete("config")
        self.assertFalse(ziel.put("BIRICON-BACKUP", b"x"))      # not part of the cloud layout

    def test_bericht_regeln(self):
        c = self.bereit()
        plan = P.neue_uuid()

        def bericht(**mehr):
            b = {"lauf_id": P.neue_uuid(), "plan_id": plan, "ziel_art": "cloud", "art": "differenz",
                 "status": "ok", "beginn": "2026-12-05T02:00:00Z", "ende": "2026-12-05T02:05:00Z",
                 "plan": {"intervall_stunden": 24}}
            b.update(mehr)
            return b
        # soft aborts become a finding only with the third in a row
        for n in (1, 2, 3):
            a = c.bericht(bericht(status="abgebrochen", code="ddl_wartet"))
            self.assertEqual(a["befunde"], ["lauf_abgebrochen"] if n == 3 else [], n)
        a = c.bericht(bericht(status="ok", repo_id=REPO, snapshot="20261205T020000Z-3f9a1c2b"))
        self.assertEqual((a["bewertung"], a["befunde"]), ("inkonsistent", ["commit_fehlt"]))
        a = c.bericht(bericht(status="fehler", code="pg_dump_fehler", db={"pg_dump_exit": 1}))
        self.assertEqual(a["befunde"], ["pg_dump_fehler"])
        a = c.bericht(bericht(status="warnung", filestore={"fehlend": 2}))
        self.assertEqual((a["bewertung"], a["befunde"]), ("warnung", ["filestore_fehlend"]))
        with self.assertRaises(P.ServerFehler) as f:
            c.bericht(bericht(status="kaputt"))
        self.assertEqual((f.exception.status, f.exception.server_code), (400, "ungueltig"))
        with self.assertRaises(P.ServerFehler) as f:
            c.bericht(bericht(repo_id=P.neue_uuid()))
        self.assertEqual(f.exception.server_code, "repo_unbekannt")
        with self.assertRaises(P.ServerFehler) as f:
            c.bericht(bericht(protokoll=["x" * 201]))
        self.assertEqual(f.exception.server_code, "ungueltig")

    def test_ueberwachung_nicht_gebucht(self):
        c = self.bereit(paket="test-klein")
        with self.assertRaises(P.ServerFehler) as f:
            c.bericht({"lauf_id": P.neue_uuid(), "plan_id": P.neue_uuid(), "ziel_art": "lokal",
                       "art": "voll", "status": "ok", "beginn": "2026-12-05T02:00:00Z",
                       "ende": "2026-12-05T02:05:00Z", "plan": {"intervall_stunden": 24}})
        self.assertEqual((f.exception.status, f.exception.server_code), (402, "ueberwachung_nicht_gebucht"))


class TestWiederholung(CloudFall):

    def test_ausgelastet_und_stoerung(self):
        self.bereit()
        gewartet = []
        ziel = CloudZiel(self.srv.url, REPO, client=self.client, warten=gewartet.append).oeffnen()
        self.srv.ausgelastet = 12       # more than 8: must not count against the tries
        self.assertEqual(ziel.exists_many([chunk_name(ID6)]), set())
        self.assertEqual(len(gewartet), 12)
        self.assertEqual(set(gewartet), {1.0})      # Retry-After is honoured
        self.srv.stoerung = 3
        del gewartet[:]
        self.assertTrue(ziel.put(chunk_name(ID6), bytes.fromhex(V6)))
        self.assertEqual(len(gewartet), 3)
        self.srv.stoerung = 50          # gives up after 8 tries
        with self.assertRaises(P.Voruebergehend) as f:
            ziel.exists_many([chunk_name(ID6)])
        self.assertEqual(f.exception.code, "ziel_nicht_erreichbar")
        self.assertEqual(50 - self.srv.stoerung, 8)

    def test_server_nicht_erreichbar(self):
        gewartet = []
        c = CloudClient("http://127.0.0.1:9", seed=SEED, warten=gewartet.append, versuche=3, timeout=2)
        with self.assertRaises(P.Voruebergehend):
            c.info()
        self.assertEqual(gewartet, [2.0, 4.0])

    def test_nur_https(self):
        with self.assertRaises(P.Endgueltig):
            CloudClient("http://backup.example.com")
        with self.assertRaises(P.Endgueltig):
            CloudClient("ftp://127.0.0.1")
        CloudClient("https://backup.example.com")       # no connection is made here

    def test_server_gewechselt(self):
        c = self.bereit()
        c.server_id = "bbs-anderer-0002"
        with self.assertRaises(P.Endgueltig) as f:
            c.info()
        self.assertTrue(f.exception.mehr.get("server_gewechselt"))

    def test_has_in_portionen(self):
        self.bereit()
        ziel = CloudZiel(self.srv.url, REPO, client=self.client, warten=kein_warten).oeffnen()
        ziel.put(chunk_name(ID6), bytes.fromhex(V6))
        namen = [chunk_name(hashlib.sha256(b"%d" % i).hexdigest()) for i in range(2500)] + [chunk_name(ID6)]
        vorher = self.srv.gezaehlt.get("POST chunks", 0)
        self.assertEqual(ziel.exists_many(namen), {chunk_name(ID6)})
        self.assertEqual(self.srv.gezaehlt["POST chunks"] - vorher, 3)


class TestLaufGegenCloud(CloudFall):
    """A real run process logic (files only) against the stand-in server."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="bbtest-", dir=os.environ.get("BBTEST_TMP"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_sichern_bericht_notfall_restore(self):
        c = self.bereit()
        zustand = os.path.join(self.tmp, "zustand")
        os.makedirs(zustand)
        C.datei_schreiben_geheim(os.path.join(zustand, "instanz.key"), SEED.hex().encode())
        mk, wk = os.urandom(32), C.wk_neu()
        C.datei_schreiben_geheim(os.path.join(zustand, "repo.key"), mk.hex().encode())
        ziel = CloudZiel(self.srv.url, REPO, client=c, warten=kein_warten).oeffnen()
        R.Repo.anlegen(ziel, REPO, mk, "", "zlib", wk)
        quelle = os.path.join(self.tmp, "addons")
        os.makedirs(os.path.join(quelle, "mod"))
        for i in range(20):
            with open(os.path.join(quelle, "mod", "f%02d.py" % i), "wb") as f:
                f.write(b"# file %d\n" % i * (50 + i * 40))

        def job(art):
            return {"art": art, "repo_id": REPO, "plan_id": P.neue_uuid(), "plan_name": "t",
                    "zustand_dir": zustand, "ohne_prio": True, "instanz_id": c.instanz_id,
                    "ziel": {"art": "cloud", "url": self.srv.url, "repo_id": REPO,
                             "instanz_id": c.instanz_id, "server_id": "bbs-test-0001"},
                    "schluessel": {"mk_datei": os.path.join(zustand, "repo.key"),
                                   "instanz_datei": os.path.join(zustand, "instanz.key")},
                    "quellen": {"db": False, "addons": [quelle]},
                    "grenzen": {"pause_mem_mb": 0, "pause_last": 10 ** 6},
                    "pruefung": {"stufe": "inhalt", "prozent": 100},
                    "bericht": {"senden": True, "url": self.srv.url, "instanz_id": c.instanz_id,
                                "server_id": "bbs-test-0001", "intervall_stunden": 24}}
        e1 = L.Lauf(job("voll")).ausfuehren()
        self.assertEqual((e1["status"], e1["code"]), ("ok", None), e1.get("log"))
        self.assertTrue(P.quittung_pruefen(c.info()["server_schluessel"], e1["quittung"]))
        self.assertTrue(e1["bericht_gesendet"])
        self.assertEqual((e1["bewertung"], e1["befunde"]), ("ok", []))
        self.assertEqual(e1["pruefung"]["ergebnis"], "ok")
        with open(os.path.join(quelle, "mod", "neu.py"), "wb") as f:
            f.write(b"new\n" * 100)
        time.sleep(1.1)
        vorher = self.srv.gezaehlt.get("PUT chunks", 0)
        e2 = L.Lauf(job("differenz")).ausfuehren()
        self.assertEqual((e2["status"], e2["art"]), ("ok", "differenz"), e2.get("log"))
        b = e2["bericht"]
        self.assertEqual(self.srv.gezaehlt["PUT chunks"] - vorher, b["chunks_neu"])
        self.assertLessEqual(b["chunks_neu"], 3)        # new file, index, manifest
        self.assertGreater(b["bytes_dedup"], 0)
        self.assertEqual(len(self.srv.berichte), 2)
        # nothing in the report tells file names
        text = json.dumps(b)
        self.assertNotIn("f01.py", text)
        self.assertNotIn(self.tmp, text)
        # emergency: new server, no instance key - restore code + recovery key
        code = self.srv.wcode_erzeugen(c.instanz_id)
        z = L.ziel_oeffnen({"art": "cloud", "url": self.srv.url, "code": code.lower()}, "lesen")
        repo = R.Repo.oeffnen(z, geheimnis=C.wk_text(wk))
        sid = bb_restore.snapshot_waehlen(repo)
        self.assertEqual(sid, e2["snapshot"])
        aus = os.path.join(self.tmp, "aus")
        r = bb_restore.wiederherstellen(repo, sid, ziel_dir=aus, platz=False)
        wieder = r["addons"][0]["pfad"]
        for name in sorted(os.listdir(os.path.join(quelle, "mod"))):
            with open(os.path.join(quelle, "mod", name), "rb") as f1, \
                    open(os.path.join(wieder, "mod", name), "rb") as f2:
                self.assertEqual(f1.read(), f2.read(), name)
        with self.assertRaises(P.ServerFehler) as f:    # the read token cannot write
            z.put(chunk_name("ab" * 32), repo.schluessel.blob(b"x")[1])
        self.assertEqual(f.exception.server_code, "zweck")
        # a read token that was issued already opens the same repository (no code, no instance key)
        token = z._token
        z2 = L.ziel_oeffnen({"art": "cloud", "url": self.srv.url, "token": token, "repo_id": repo.repo_id}, "lesen")
        repo2 = R.Repo.oeffnen(z2, geheimnis=C.wk_text(wk))
        self.assertEqual(bb_restore.snapshot_waehlen(repo2), e2["snapshot"])
        self.assertEqual(repo2.manifest(sid)["snapshot"], sid)
        with self.assertRaises(P.BackupFehler):
            L.ziel_oeffnen({"art": "cloud", "url": self.srv.url, "token": token}, "lesen")     # needs the repository
        z3 = L.ziel_oeffnen({"art": "cloud", "url": self.srv.url, "token": "x" * 40, "repo_id": repo.repo_id}, "lesen")
        with self.assertRaises(P.BackupFehler):
            R.Repo.oeffnen(z3, geheimnis=C.wk_text(wk))
        with self.assertRaises(P.ServerFehler) as f:
            L.ziel_oeffnen({"art": "cloud", "url": self.srv.url, "code": "AAAAA-AAAAA-AAAAA-AAAAAA"}, "lesen")
        self.assertEqual((f.exception.status, f.exception.server_code), (403, "code_ungueltig"))

    def test_quota_beendet_lauf(self):
        c = self.bereit(paket="test-klein")
        zustand = os.path.join(self.tmp, "z")
        os.makedirs(zustand)
        C.datei_schreiben_geheim(os.path.join(zustand, "instanz.key"), SEED.hex().encode())
        mk = os.urandom(32)
        C.datei_schreiben_geheim(os.path.join(zustand, "repo.key"), mk.hex().encode())
        ziel = CloudZiel(self.srv.url, REPO, client=c, warten=kein_warten).oeffnen()
        R.Repo.anlegen(ziel, REPO, mk, "", "keine", C.wk_neu())
        quelle = os.path.join(self.tmp, "gross")
        os.makedirs(quelle)
        with open(os.path.join(quelle, "a.bin"), "wb") as f:
            f.write(os.urandom(3 * 1024 * 1024))
        e = L.Lauf({"art": "voll", "repo_id": REPO, "zustand_dir": zustand, "ohne_prio": True,
                    "instanz_id": c.instanz_id,
                    "ziel": {"art": "cloud", "url": self.srv.url, "repo_id": REPO,
                             "instanz_id": c.instanz_id, "server_id": "bbs-test-0001"},
                    "schluessel": {"mk_datei": os.path.join(zustand, "repo.key"),
                                   "instanz_datei": os.path.join(zustand, "instanz.key")},
                    "quellen": {"db": False, "addons": [quelle]},
                    "grenzen": {"pause_mem_mb": 0, "pause_last": 10 ** 6}}).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("fehler", "quota_ueberschritten"), e.get("log"))
        self.assertEqual(self.srv.repos[REPO]["snapshots"], {})


if __name__ == "__main__":
    unittest.main()
