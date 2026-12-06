# SPDX-License-Identifier: AGPL-3.0-or-later
"""Repository, run logic, restore and retention on a local target.
No Odoo, no database (see test_lib_db.py for PostgreSQL)."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lib import bb_crypto as C, bb_proto as P, bb_repo as R, bb_lauf as L, bb_restore
    from lib import bb_quelle as Q
    from lib.ziele.lokal import LokalZiel, pfad_bedenken
    from lib.ziele import sftp
    from lib.ziele.base import chunk_name
else:
    from ..lib import bb_crypto as C, bb_proto as P, bb_repo as R, bb_lauf as L, bb_restore
    from ..lib import bb_quelle as Q
    from ..lib.ziele.lokal import LokalZiel, pfad_bedenken
    from ..lib.ziele import sftp
    from ..lib.ziele.base import chunk_name

MODUL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = "0f8fad5b-d9cb-469f-a165-70867728950e"


class LokalFall(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bbtest-", dir=os.environ.get("BBTEST_TMP"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pfad = os.path.join(self.tmp, "repo")
        self.zustand = os.path.join(self.tmp, "zustand")
        os.makedirs(self.zustand)
        self.mk, self.wk = os.urandom(32), C.wk_neu()
        self.seed = P.schluessel_neu()
        C.datei_schreiben_geheim(os.path.join(self.zustand, "repo.key"), self.mk.hex().encode())
        C.datei_schreiben_geheim(os.path.join(self.zustand, "instanz.key"), self.seed.hex().encode())

    def anlegen(self, **mehr):
        return R.Repo.anlegen(LokalZiel(self.pfad, fsync=False), REPO, self.mk, "", "zlib", self.wk, **mehr)

    def baum(self, name="addons", n=30):
        w = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(w, "mod", "sub", "__pycache__"), exist_ok=True)
        for i in range(n):
            with open(os.path.join(w, "mod", "f%03d.py" % i), "wb") as f:
                f.write((b"line %d\n" % i) * (20 + 37 * i))
        with open(os.path.join(w, "mod", "sub", "gross.bin"), "wb") as f:
            f.write(os.urandom(300000))
        with open(os.path.join(w, "mod", "sub", "__pycache__", "x.pyc"), "wb") as f:
            f.write(b"cache")
        with open(os.path.join(w, "mod", "weg.pyc"), "wb") as f:
            f.write(b"cache")
        return w

    def filestore(self, n=25):
        w = os.path.join(self.tmp, "filestore")
        for i in range(n):
            d = (b"attachment %d " % i) * (10 + 211 * i)
            h = hashlib.sha1(d).hexdigest()
            os.makedirs(os.path.join(w, h[:2]), exist_ok=True)
            with open(os.path.join(w, h[:2], h), "wb") as f:
                f.write(d)
        os.makedirs(os.path.join(w, "checklist"), exist_ok=True)
        return w

    def job(self, art="differenz", **quellen):
        return {"art": art, "repo_id": REPO, "plan_id": "11111111-1111-4111-8111-111111111111",
                "zustand_dir": self.zustand, "ohne_prio": True,
                "ziel": {"art": "lokal", "pfad": self.pfad},
                "schluessel": {"mk_datei": os.path.join(self.zustand, "repo.key"),
                               "instanz_datei": os.path.join(self.zustand, "instanz.key")},
                "quellen": dict({"db": False}, **quellen),
                "grenzen": {"pause_mem_mb": 0, "pause_last": 10 ** 6, "reserve_prozent": 0,
                            "reserve_mb": 50},
                "pruefung": {"stufe": "inhalt", "prozent": 100}}

    def lauf(self, art="differenz", **quellen):
        e = L.Lauf(self.job(art, **quellen)).ausfuehren()
        return e

    def repo(self):
        return R.Repo.oeffnen(LokalZiel(self.pfad, fsync=False), mk=self.mk)


class TestRepo(LokalFall):

    def test_anlegen_oeffnen_schluessel(self):
        repo = self.anlegen(passphrase="correct horse")
        self.assertTrue(os.path.isfile(os.path.join(self.pfad, "BIRICON-BACKUP")))
        with open(os.path.join(self.pfad, "config")) as f:
            c = json.load(f)
        self.assertEqual((c["v"], c["repo"], c["kompression"]), (1, REPO, "zlib"))
        self.assertEqual(c["chunker"], {"fest": 4194304, "zeilen": {"min": 262144, "d": 1048576, "max": 4194304}})
        self.assertEqual(repo.ziel.faecher(), ["passphrase-1", "wiederherstellung"])
        # the stored objects never contain the master key
        for name, _g in repo.ziel.list(""):
            self.assertNotIn(self.mk, repo.ziel.get(name))
            self.assertNotIn(self.mk.hex().encode(), repo.ziel.get(name))
        z = LokalZiel(self.pfad)
        for geheimnis in (C.wk_text(self.wk), C.wk_text(self.wk).lower(), self.wk, "correct horse"):
            r = R.Repo.oeffnen(z, geheimnis=geheimnis)
            self.assertEqual(r.schluessel.k_enc, repo.schluessel.k_enc)
        for falsch in ("wrong", C.wk_text(os.urandom(32))):
            with self.assertRaises(C.SchluesselFehler):
                R.Repo.oeffnen(z, geheimnis=falsch)
        with self.assertRaises(P.Endgueltig):       # never initialise twice
            R.Repo.anlegen(z, P.neue_uuid(), os.urandom(32), wiederherstellungsschluessel=self.wk)

    def test_marker_fehlt(self):
        self.anlegen()
        os.unlink(os.path.join(self.pfad, "BIRICON-BACKUP"))
        with self.assertRaises(P.Voruebergehend):   # unmounted share: never write into the mount point
            self.repo()
        e = self.lauf("voll", addons=[self.baum()])
        self.assertEqual((e["status"], e["code"]), ("fehler", "ziel_nicht_erreichbar"))

    def test_lokal_ziel(self):
        z = LokalZiel(self.pfad)
        self.assertGreater(z.pruefen()["frei_bytes"], 0)
        self.assertTrue(z.put("chunks/ab/abcd", b"eins"))
        self.assertFalse(z.put("chunks/ab/abcd", b"zwei"))          # first writer wins
        self.assertEqual(z.get("chunks/ab/abcd"), b"eins")
        self.assertTrue(z.put("config", b"neu", ueberschreiben=True))
        self.assertEqual(z.exists_many(["chunks/ab/abcd", "chunks/ab/nein"]), {"chunks/ab/abcd"})
        self.assertEqual(sorted(z.list("chunks/")), [("chunks/ab/abcd", 4)])
        self.assertEqual(os.listdir(os.path.join(self.pfad, "tmp")), [])    # no half objects left
        for boese in ("../x", "/etc/passwd", "a/../../b", "a b", "a//b"):
            with self.assertRaises(P.Endgueltig):
                z.put(boese, b"x")
        with self.assertRaises(P.NichtGefunden):
            z.get("chunks/zz/nichts")
        z.delete("chunks/ab/abcd")
        self.assertFalse(z.exists("chunks/ab/abcd"))
        with self.assertRaises(P.NichtErlaubt):
            LokalZiel(self.pfad, nur_anhaengen=True).delete("config")
        with self.assertRaises(P.Endgueltig):
            LokalZiel("relativ/pfad")

    def test_pfad_bedenken(self):
        data = os.path.join(self.tmp, "data")
        os.makedirs(os.path.join(data, "x"))
        self.assertIn("unter_data_dir", pfad_bedenken(os.path.join(data, "x", "repo"), data))
        self.assertIn("gleiches_geraet", pfad_bedenken(self.pfad, data))
        self.assertIn("unter_addons", pfad_bedenken(os.path.join(self.tmp, "a", "r"), None,
                                                    [os.path.join(self.tmp, "a")]))

    def test_sftp_ohne_paramiko(self):
        if sftp.VORHANDEN:
            self.skipTest("paramiko is installed")
        with self.assertRaises(P.Endgueltig) as f:
            sftp.SftpZiel("host.example", "/backup", "user", passwort="x", host_key="SHA256:abc")
        self.assertIn("paramiko", str(f.exception))
        e = L.Lauf(dict(self.job("voll"), ziel={"art": "sftp", "host": "h", "pfad": "/b",
                                                "host_key": "SHA256:x"})).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("fehler", "ziel_nicht_erreichbar"))

    def test_sftp_fingerabdruck(self):
        self.assertEqual(sftp.fingerabdruck(b"abc"), "SHA256:ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0")


class TestLauf(LokalFall):

    def test_voll_differenz_restore(self):
        self.anlegen()
        addons, fs = self.baum(), self.filestore()
        konf = os.path.join(self.tmp, "odoo.conf")
        with open(konf, "w") as f:
            f.write("[options]\nadmin_passwd = supergeheim\ndb_user = odoo\n")
        e1 = self.lauf("differenz", addons=[addons], filestore=fs, konfig=konf)
        self.assertEqual((e1["status"], e1["art"]), ("ok", "voll"), e1["log"])   # no predecessor
        b1 = e1["bericht"]
        self.assertEqual(b1["chunks_neu"], b1["chunks_gesamt"])
        self.assertEqual(b1["filestore"]["dateien"], 25)
        self.assertEqual(b1["addons"]["dateien"], 31)       # caches left out
        self.assertEqual(e1["pruefung"]["ergebnis"], "ok")
        # second run without changes: only the manifest is new
        e2 = self.lauf("differenz", addons=[addons], filestore=fs, konfig=konf)
        self.assertEqual((e2["status"], e2["art"]), ("ok", "differenz"), e2["log"])
        b2 = e2["bericht"]
        self.assertEqual(b2["chunks_neu"], 1)
        self.assertEqual(b2["filestore"]["neu"], 0)         # nothing read again
        self.assertEqual(b2["bytes_logisch"], b1["bytes_logisch"])
        self.assertGreaterEqual(b2["bytes_dedup"], b2["bytes_logisch"])
        # change: one new attachment, one changed file
        d = b"brand new attachment"
        h = hashlib.sha1(d).hexdigest()
        os.makedirs(os.path.join(fs, h[:2]), exist_ok=True)
        with open(os.path.join(fs, h[:2], h), "wb") as f:
            f.write(d)
        with open(os.path.join(addons, "mod", "f003.py"), "ab") as f:
            f.write(b"changed\n")
        time.sleep(1.1)
        e3 = self.lauf("differenz", addons=[addons], filestore=fs, konfig=konf)
        b3 = e3["bericht"]
        self.assertEqual((e3["status"], b3["filestore"]["neu"]), ("ok", 1), e3["log"])
        self.assertLessEqual(b3["chunks_neu"], 5)           # 2 data, 2 indexes, manifest
        # every snapshot is complete by itself
        repo = self.repo()
        self.assertEqual([s["art"] for s in repo.snapshots()], ["voll", "differenz", "differenz"])
        for s in repo.snapshots():
            self.assertEqual(repo.pruefen(s["snapshot"], "inhalt", 100, P.pub_roh(self.seed))["ergebnis"], "ok")
        m = repo.manifest(e3["snapshot"])
        self.assertEqual(m["vorgaenger"], e2["snapshot"])
        self.assertIn("cryptography", m["python_pakete"])
        self.assertEqual(m["teile"]["konfig"]["geschwaerzt"], 1)
        # restore and compare everything
        aus = os.path.join(self.tmp, "aus")
        r = bb_restore.wiederherstellen(repo, e3["snapshot"], ziel_dir=aus, platz=False)
        self.assertEqual(r["filestore"]["dateien"], 26)
        self.vergleich(fs, r["filestore"]["pfad"], ("checklist",))
        self.vergleich(addons, r["addons"][0]["pfad"], ("__pycache__",), (".pyc",))
        with open(os.path.join(aus, "odoo.conf.wiederhergestellt")) as f:
            text = f.read()
        self.assertNotIn("supergeheim", text)
        self.assertIn("db_user = odoo", text)
        self.assertTrue(os.path.isfile(os.path.join(aus, "requirements-wiederherstellung.txt")))
        # the older state is restorable too and does not contain the new file
        aus1 = os.path.join(self.tmp, "aus1")
        r1 = bb_restore.wiederherstellen(repo, e1["snapshot"], ziel_dir=aus1, platz=False)
        self.assertEqual(r1["filestore"]["dateien"], 25)
        with self.assertRaises(P.Endgueltig):               # never into a filled folder
            bb_restore.wiederherstellen(repo, e1["snapshot"], ziel_dir=aus1, platz=False)
        # the plain secret is nowhere in the repository (it is encrypted anyway)
        for name, _g in repo.ziel.list("chunks/"):
            self.assertNotIn(b"supergeheim", repo.ziel.get(name))

    def vergleich(self, a, b, ohne_ordner=(), ohne_endung=()):
        def dateien(w):
            aus = {}
            for ordner, unter, namen in os.walk(w):
                unter[:] = [u for u in unter if u not in ohne_ordner]
                for n in namen:
                    if n.endswith(tuple(ohne_endung)) if ohne_endung else False:
                        continue
                    with open(os.path.join(ordner, n), "rb") as f:
                        aus[os.path.relpath(os.path.join(ordner, n), w)] = hashlib.sha256(f.read()).hexdigest()
            return aus
        self.assertEqual(dateien(a), dateien(b))

    def test_stand_nach_datum(self):
        self.anlegen()
        addons = self.baum(n=3)
        sids = []
        for _i in range(3):
            sids.append(self.lauf("voll", addons=[addons])["snapshot"])
            time.sleep(1.1)
        repo = self.repo()
        staende = [s["stand"] for s in repo.snapshots()]
        self.assertEqual(bb_restore.snapshot_waehlen(repo), sids[2])
        self.assertEqual(bb_restore.snapshot_waehlen(repo, datum=staende[1]), sids[1])
        self.assertEqual(bb_restore.snapshot_waehlen(repo, datum=P.zeit_text(P.zeit_wert(staende[2]) - 1)), sids[1])
        self.assertEqual(bb_restore.snapshot_waehlen(repo, datum=time.strftime("%Y-%m-%d", time.gmtime())), sids[2])
        with self.assertRaises(P.NichtGefunden):
            bb_restore.snapshot_waehlen(repo, datum="2020-01-01")
        self.assertEqual(bb_restore.snapshot_waehlen(repo, snapshot=sids[0]), sids[0])

    def test_filestore_beschaedigt_und_fehlend(self):
        self.anlegen()
        fs = self.filestore(n=6)
        namen = sorted(Q.Filestore(fs, None).namen_auf_platte())
        with open(os.path.join(fs, namen[0]), "ab") as f:      # content no longer matches the name
            f.write(b"bit rot")
        e = self.lauf("voll", filestore=fs)
        self.assertEqual(e["status"], "warnung", e["log"])
        self.assertEqual(e["bericht"]["filestore"]["beschaedigt"], 1)
        self.assertEqual(e["bericht"]["filestore"]["dateien"], 5)
        self.assertIn({"code": "filestore_beschaedigt", "anzahl": 1}, e["warnungen"])
        # the report tells numbers, never names
        self.assertNotIn(namen[0], json.dumps(e["bericht"]))

    def test_pruefung_findet_schaeden(self):
        self.anlegen()
        e = self.lauf("voll", addons=[self.baum()])
        repo = self.repo()
        sid = e["snapshot"]
        chunks = sorted(n for n, _g in repo.ziel.list("chunks/"))
        opfer = os.path.join(self.pfad, chunks[3])
        with open(opfer, "rb") as f:
            original = f.read()
        kaputt = bytearray(original)
        kaputt[30] ^= 1
        with open(opfer, "wb") as f:
            f.write(bytes(kaputt))
        self.assertEqual(repo.pruefen(sid, "vorhanden")["ergebnis"], "ok")
        for stufe in ("unversehrt", "inhalt"):
            p = repo.pruefen(sid, stufe, 100)
            self.assertEqual((p["ergebnis"], p["fehler"]), ("fehler", 1), stufe)
        os.unlink(opfer)
        p = repo.pruefen(sid, "vorhanden")
        self.assertEqual((p["ergebnis"], p["fehler"]), ("fehler", 1))
        # a verify job reports the failure with its code
        e2 = L.Lauf(dict(self.job("pruefung"), snapshot=sid)).ausfuehren()
        self.assertEqual((e2["status"], e2["code"]), ("fehler", "pruefung_fehlgeschlagen"))
        self.assertEqual(e2["bericht"]["art"], "pruefung")
        self.assertEqual(e2["bericht"]["pruefung"]["ergebnis"], "fehler")
        # a full run heals the gap (has for ALL chunks), a difference run would not look
        e3 = self.lauf("voll", addons=[os.path.join(self.tmp, "addons")])
        self.assertEqual(e3["status"], "ok", e3["log"])
        self.assertEqual(repo.pruefen(sid, "inhalt", 100)["ergebnis"], "ok")
        # tampered envelope
        with open(os.path.join(self.pfad, "snapshots", sid + ".json")) as f:
            s = json.load(f)
        s["umschlag"]["bytes_logisch"] += 1
        with open(os.path.join(self.pfad, "snapshots", sid + ".json"), "w") as f:
            json.dump(s, f)
        p = repo.pruefen(sid, "vorhanden", pub=P.pub_roh(self.seed))
        self.assertEqual(p["ergebnis"], "fehler")

    def test_wiederaufnahme_nach_abbruch(self):
        self.anlegen()
        addons = self.baum(n=60)
        j = self.job("voll", addons=[addons])
        lauf = L.Lauf(j)
        zaehler = [0]
        echt = lauf.takt

        def takt():
            zaehler[0] += 1
            if zaehler[0] == 40:        # the user stops the run in the middle
                open(lauf.stopp_datei, "w").close()
                lauf.abbrechen("abgebrochen_benutzer")
            echt()
        lauf.takt = takt
        e = lauf.ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("abgebrochen", "abgebrochen_benutzer"))
        repo = self.repo()
        self.assertEqual(repo.snapshots(), [])                  # nothing half committed
        schon = len(list(repo.ziel.list("chunks/")))
        e2 = self.lauf("voll", addons=[addons])
        self.assertEqual(e2["status"], "ok", e2["log"])
        gesamt = e2["bericht"]["chunks_gesamt"]
        self.assertEqual(e2["bericht"]["chunks_neu"], gesamt - schon)   # the rest only
        self.assertFalse(os.path.exists(os.path.join(self.zustand, "laeuft")))

    def test_sperre_je_plan(self):
        self.anlegen()
        addons = self.baum(n=2)
        sperre = L.Sperre(os.path.join(self.zustand, "plan-11111111-1111-4111-8111-111111111111.lock"))
        with open(sperre.pfad, "w") as f:
            f.write(str(os.getppid()))                          # a living foreign process
        e = self.lauf("voll", addons=[addons])
        self.assertEqual(e["status"], "abgebrochen")
        self.assertTrue(os.path.exists(sperre.pfad))            # foreign lock untouched
        with open(sperre.pfad, "w") as f:
            f.write("999999999")                                # dead process: taken over
        e = self.lauf("voll", addons=[addons])
        self.assertEqual(e["status"], "ok", e["log"])
        self.assertFalse(os.path.exists(sperre.pfad))

    def test_fremdes_repo_und_schluessel(self):
        self.anlegen()
        j = self.job("voll", addons=[self.baum(n=2)])
        e = L.Lauf(dict(j, repo_id=P.neue_uuid())).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("fehler", "fremde_datenbank"))
        os.unlink(os.path.join(self.zustand, "repo.key"))
        e = L.Lauf(j).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("fehler", "schluessel_fehlt"))

    def test_status_und_ergebnisdatei(self):
        self.anlegen()
        lauf = L.Lauf(self.job("voll", addons=[self.baum(n=2)]))
        e = lauf.ausfuehren()
        st = L.json_lesen(lauf.status_datei)
        self.assertEqual((st["phase"], st["fortschritt"], st["pid"]), ("fertig", 100, os.getpid()))
        self.assertEqual(oct(os.stat(lauf.status_datei).st_mode & 0o777), "0o600")
        self.assertEqual(L.json_lesen(lauf.ergebnis_datei)["snapshot"], e["snapshot"])
        # report: mandatory fields of protocol §7, bounded log
        b = e["bericht"]
        for feld in ("lauf_id", "plan_id", "ziel_art", "art", "status", "beginn", "ende"):
            self.assertTrue(b[feld], feld)
        self.assertEqual((b["ziel_art"], b["repo_id"], b["plan"]["intervall_stunden"]), ("lokal", None, 24))
        self.assertLessEqual(len(b["protokoll"]), 40)
        self.assertTrue(all(len(z) <= 200 for z in b["protokoll"]))
        self.assertNotIn(self.tmp, json.dumps(b))
        P.kanonisch(b)      # no floats anywhere

    def test_aufbewahrung(self):
        self.anlegen()
        addons = self.baum(n=4)
        sids = []
        for i in range(4):
            with open(os.path.join(addons, "mod", "lauf%d.bin" % i), "wb") as f:
                f.write(os.urandom(5000))
            if i:
                os.unlink(os.path.join(addons, "mod", "lauf%d.bin" % (i - 1)))
            sids.append(self.lauf("voll", addons=[addons])["snapshot"])
            time.sleep(1.1)
        repo = self.repo()
        vorher = len(list(repo.ziel.list("chunks/")))
        trocken = repo.aufraeumen({"letzte": 2}, trockenlauf=True, mindestalter_s=0)
        self.assertEqual(trocken["snapshots_geloescht"], sids[:2])
        self.assertEqual(len(repo.snapshots()), 4)                      # dry run deletes nothing
        self.assertEqual(len(list(repo.ziel.list("chunks/"))), vorher)
        # chunks younger than the minimum age stay (a running backup may need them)
        r = repo.aufraeumen({"letzte": 2}, mindestalter_s=3600)
        self.assertEqual((r["snapshots_geloescht"], r["chunks_geloescht"]), (sids[:2], 0))
        r = repo.aufraeumen({"letzte": 1}, mindestalter_s=0)
        self.assertEqual(r["snapshots_geloescht"], [sids[2]])
        self.assertGreater(r["chunks_geloescht"], 0)
        self.assertEqual([s["snapshot"] for s in repo.snapshots()], [sids[3]])
        self.assertEqual(repo.pruefen(sids[3], "inhalt", 100)["ergebnis"], "ok")    # survivor intact
        aus = os.path.join(self.tmp, "aus")
        bb_restore.wiederherstellen(repo, sids[3], ziel_dir=aus, platz=False)
        self.assertTrue(os.path.isfile(os.path.join(aus, "addons", "addons", "mod", "lauf3.bin")))
        # append-only targets refuse
        nur = R.Repo.oeffnen(LokalZiel(self.pfad, nur_anhaengen=True), mk=self.mk)
        with self.assertRaises(P.NichtErlaubt):
            nur.aufraeumen({"letzte": 1})

    def test_symlinks_und_schleifen(self):
        self.anlegen()
        addons = self.baum(n=2)
        echt = os.path.join(self.tmp, "extern", "modx")
        os.makedirs(echt)
        with open(os.path.join(echt, "__manifest__.py"), "w") as f:
            f.write("{}\n")
        os.symlink(echt, os.path.join(addons, "modx"))                  # module folder via symlink
        os.symlink(addons, os.path.join(addons, "mod", "schleife"))     # loop
        os.symlink("/nonexistent/target", os.path.join(addons, "mod", "tot"))
        e = self.lauf("voll", addons=[addons])
        self.assertEqual(e["status"], "ok", e["log"])
        aus = os.path.join(self.tmp, "aus")
        r = bb_restore.wiederherstellen(self.repo(), e["snapshot"], ziel_dir=aus, platz=False)
        w = r["addons"][0]["pfad"]
        self.assertTrue(os.path.isfile(os.path.join(w, "modx", "__manifest__.py")))  # content, not link
        self.assertFalse(os.path.islink(os.path.join(w, "modx")))
        self.assertEqual(os.readlink(os.path.join(w, "mod", "tot")), "/nonexistent/target")

    def test_bandbreite(self):
        """Upload limit: the mean rate stays within +-10 % (criterion A12, scaled down)."""
        self.anlegen()
        w = os.path.join(self.tmp, "gross")
        os.makedirs(w)
        for i in range(12):
            with open(os.path.join(w, "%02d.bin" % i), "wb") as f:
                f.write(os.urandom(100 * 1024))
        j = self.job("voll", addons=[w])
        j["grenzen"]["bandbreite_kib_s"] = 200
        j["pruefung"] = {"stufe": "keine"}
        t = time.monotonic()
        e = L.Lauf(j).ausfuehren()
        dauer = time.monotonic() - t
        self.assertEqual(e["status"], "ok", e["log"])
        rate = e["bericht"]["bytes_neu"] / dauer / 1024.0
        self.assertLessEqual(rate, 220, "%.0f KiB/s" % rate)
        self.assertGreaterEqual(rate, 150, "%.0f KiB/s" % rate)


class TestNotfallwerkzeug(LokalFall):

    def test_pyz_laeuft_ohne_modul(self):
        """The emergency tool from the repository works on its own."""
        werkzeug = R.werkzeug_bauen(MODUL)
        self.anlegen(werkzeug=werkzeug)
        e = self.lauf("voll", addons=[self.baum(n=3)])
        namen = [n for n, _g in LokalZiel(self.pfad).list("werkzeug/")]
        self.assertEqual(len(namen), 1)
        pyz = os.path.join(self.tmp, "bbackup.pyz")
        shutil.copy(os.path.join(self.pfad, namen[0]), pyz)
        env = dict(os.environ, BBACKUP_SCHLUESSEL=C.wk_text(self.wk), PYTHONPATH="")
        leer = os.path.join(self.tmp, "leer")       # fresh state folder: no key file, like a new server
        r = subprocess.run([sys.executable, pyz, "list", "--ziel", self.pfad, "--zustand", leer, "--json"],
                           capture_output=True, text=True, env=env, cwd=self.tmp, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([s["snapshot"] for s in json.loads(r.stdout)], [e["snapshot"]])
        aus = os.path.join(self.tmp, "aus")
        r = subprocess.run([sys.executable, pyz, "restore", "--ziel", self.pfad, "--zustand", leer,
                            "--zielordner", aus, "--datum", time.strftime("%Y-%m-%d", time.gmtime())],
                           capture_output=True, text=True, env=env, cwd=self.tmp, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isfile(os.path.join(aus, "addons", "addons", "mod", "f001.py")))
        self.assertIn("Restored snapshot", r.stdout)
        r = subprocess.run([sys.executable, pyz, "verify", "--ziel", self.pfad, "--zustand", leer, "--alle"],
                           capture_output=True, text=True, env=env, cwd=self.tmp, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        env["BBACKUP_SCHLUESSEL"] = "wrong passphrase"
        r = subprocess.run([sys.executable, pyz, "list", "--ziel", self.pfad, "--zustand", leer],
                           capture_output=True, text=True, env=env, cwd=self.tmp, timeout=120)
        self.assertEqual(r.returncode, 3)       # 3 = wrong key or passphrase
        self.assertIn("schluessel_fehlt", r.stderr)

    def test_cli_init_backup(self):
        cli = os.path.join(MODUL, "cli", "bbackup.py")
        z = os.path.join(self.tmp, "z2")
        ziel = os.path.join(self.tmp, "repo2")
        r = subprocess.run([sys.executable, cli, "init", "--ziel", ziel, "--zustand", z],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"([0-9A-Z]{5}-){10}[0-9A-Z]{5}")
        schluessel = [n for n in os.listdir(z) if n.startswith("repo-")]
        self.assertEqual(oct(os.stat(os.path.join(z, schluessel[0])).st_mode & 0o777), "0o600")
        r = subprocess.run([sys.executable, cli, "backup", "--ziel", ziel, "--zustand", z, "--addons",
                            self.baum(n=3), "--pause-mem", "0", "--pause-last", "1000000",
                            "--reserve-prozent", "0", "--reserve-mb", "50", "--json"],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        e = json.loads(r.stdout)
        self.assertEqual(e["status"], "ok")
        self.assertEqual(e["prio"]["nice"], 19)             # the tool lowers its own priority
        r = subprocess.run([sys.executable, cli, "init", "--ziel", ziel, "--zustand", z],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 2)                   # never initialise twice


if __name__ == "__main__":
    unittest.main()
