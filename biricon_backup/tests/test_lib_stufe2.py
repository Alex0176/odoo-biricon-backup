# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage 2: FTP/FTPS and SMB targets, bandwidth profile, batch upload and the
other protocol extensions, resume after a killed run, the CLI commands ``key`` and ``prune``, Odoo.sh portions and the
operating system helpers.  No Odoo."""
import calendar
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
import types
import unittest
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from lib import bb_crypto as C, bb_proto as P, bb_repo as R, bb_lauf as L, bb_restore
    from lib import bb_sys as S
    from lib.ziele import ftp as ftp_ziel, smb as smb_ziel
    from lib.ziele.base import chunk_name
    from lib.ziele.cloud import CloudClient, CloudZiel
    from fake_cloud import ERWEITERUNGEN, FakeCloud
    from mini_ftp import MiniFtp, zertifikat
    from test_lib_repo import LokalFall, REPO
    from test_lib_db import DbFall, PRAEFIX, psql
    from test_lib_cloud import CloudFall, kein_warten
    from test_lib_format import SEED
else:
    from ..lib import bb_crypto as C, bb_proto as P, bb_repo as R, bb_lauf as L, bb_restore
    from ..lib import bb_sys as S
    from ..lib.ziele import ftp as ftp_ziel, smb as smb_ziel
    from ..lib.ziele.base import chunk_name
    from ..lib.ziele.cloud import CloudClient, CloudZiel
    from .fake_cloud import ERWEITERUNGEN, FakeCloud
    from .mini_ftp import MiniFtp, zertifikat
    from .test_lib_repo import LokalFall, REPO
    from .test_lib_db import DbFall, PRAEFIX, psql
    from .test_lib_cloud import CloudFall, kein_warten
    from .test_lib_format import SEED

MODUL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(MODUL, "cli", "bbackup.py")


def gleich(test, a, b, ohne=("__pycache__",), ohne_endung=(".pyc",)):
    """Compare two directory trees by content."""
    def baum(w):
        aus = {}
        for ordner, unter, dateien in os.walk(w):
            unter[:] = [u for u in unter if u not in ohne]
            for d in dateien:
                if d.endswith(ohne_endung):
                    continue
                with open(os.path.join(ordner, d), "rb") as f:
                    aus[os.path.relpath(os.path.join(ordner, d), w)] = hashlib.sha256(f.read()).hexdigest()
        return aus
    test.assertEqual(baum(a), baum(b))


# ---------------------------------------------------------------- FTP

class FtpFall(LokalFall):
    tls = False

    def setUp(self):
        super().setUp()
        self.wurzel = os.path.join(self.tmp, "ftp")
        os.makedirs(self.wurzel)
        cert = key = None
        self.ca = None
        if self.tls:
            cert, key = zertifikat(self.tmp)
            self.ca = cert
        self.srv = MiniFtp(self.wurzel, cert=cert, key=key).start()
        self.addCleanup(self.srv.stop)

    def ziel(self, **mehr):
        k = {"benutzer": "backup", "passwort": "geheim", "port": self.srv.port, "tls": self.tls,
             "ca_datei": self.ca, "timeout": 10}
        k.update(mehr)
        z = ftp_ziel.FtpZiel("127.0.0.1", "/repo", **k)
        self.addCleanup(z.schliessen)
        return z

    def ftp_job(self, art="differenz", **quellen):
        j = self.job(art, **quellen)
        j["ziel"] = {"art": "ftp", "host": "127.0.0.1", "port": self.srv.port, "benutzer": "backup",
                     "pfad": "/repo", "tls": self.tls, "ca_datei": self.ca}
        return j


class TestFtp(FtpFall):

    def test_grundfunktionen(self):
        z = self.ziel()
        self.assertIsNone(z.pruefen()["frei_bytes"])
        self.assertTrue(z.put("config", b"{}"))
        self.assertFalse(z.put("config", b"anders"), "write once: an existing name is left alone")
        self.assertEqual(z.get("config"), b"{}")
        self.assertTrue(z.put("config", b"neu", ueberschreiben=True))
        self.assertEqual(z.get("config"), b"neu")
        ids = [hashlib.sha256(b"%d" % i).hexdigest() for i in range(12)]
        for i in ids[:8]:
            z.put(chunk_name(i), os.urandom(300))
        namen = [chunk_name(i) for i in ids]
        self.assertEqual(z.exists_many(namen), set(namen[:8]))
        self.assertTrue(z.exists(namen[0]))
        self.assertFalse(z.exists(namen[9]))
        self.assertEqual(sorted(n for n, _g in z.list("chunks/")), sorted(namen[:8]))
        self.assertEqual({g for _n, g in z.list("chunks/")}, {300})
        with self.assertRaises(P.NichtGefunden):
            z.get(namen[10])
        self.assertLess(z.alter(namen[0]), 120)
        z.delete(namen[0])
        self.assertFalse(z.exists(namen[0]))
        # atomic: nothing is left in tmp/, objects were renamed into place
        self.assertEqual(os.listdir(os.path.join(self.wurzel, "repo", "tmp")), [])
        self.assertIn("RNTO", self.srv.befehle)
        self.assertEqual(z.faehigkeiten()["nur_anhaengen"], False)
        with self.assertRaises(P.NichtErlaubt):
            self.ziel(nur_anhaengen=True).delete("config")

    def test_ohne_mlsd(self):
        self.srv.ohne_mlsd = True
        z = self.ziel()
        ids = [hashlib.sha256(b"x%d" % i).hexdigest() for i in range(5)]
        for i in ids:
            z.put(chunk_name(i), b"inhalt")
        self.assertEqual(sorted(n for n, _g in z.list("chunks/")), sorted(chunk_name(i) for i in ids))
        self.assertIn("NLST", self.srv.befehle)
        self.assertEqual(len(z.exists_many([chunk_name(i) for i in ids] + [chunk_name("f" * 64)])), 5)

    def test_fehlerklassen(self):
        with self.assertRaises(P.Anmeldung):
            self.ziel(passwort="falsch").pruefen()
        z = self.ziel()
        z.pruefen()
        self.srv.stoerung = 1
        with self.assertRaises(P.Voruebergehend):
            z.put("keys/a", b"1")
        self.assertTrue(z.put("keys/a", b"1"), "a new connection is opened after the failure")
        self.srv.voll = True
        with self.assertRaises(P.KeinPlatz):
            z.put("keys/b", b"1")
        with self.assertRaises(P.Endgueltig):
            ftp_ziel.FtpZiel("127.0.0.1", "relativ")
        self.srv.stop()
        with self.assertRaises(P.Voruebergehend):
            ftp_ziel.FtpZiel("127.0.0.1", "/repo", port=self.srv.port, tls=False, timeout=3).pruefen()

    def test_lauf_voll_differenz_wiederherstellung(self):
        quelle, fs = self.baum(), self.filestore()
        R.Repo.anlegen(self.ziel(), REPO, self.mk, "", "zlib", self.wk)
        with mock.patch.dict(os.environ, {"BBACKUP_ZIEL_GEHEIMNIS": "geheim"}):
            self.srv.stoerung = 2       # the run rides out two dropped connections (waits 2 s + 4 s)
            e1 = L.Lauf(self.ftp_job("voll", addons=[quelle], filestore=fs)).ausfuehren()
            self.assertEqual((e1["status"], e1["code"]), ("ok", None), e1.get("log"))
            self.assertEqual(e1["bericht"]["ziel_art"], "ftp")
            with open(os.path.join(quelle, "mod", "neu.py"), "w") as f:
                f.write("x = 1\n" * 500)
            e2 = L.Lauf(self.ftp_job("differenz", addons=[quelle], filestore=fs)).ausfuehren()
            self.assertEqual(e2["status"], "ok", e2.get("log"))
            self.assertLess(e2["bericht"]["chunks_neu"], 6)
            repo = R.Repo.oeffnen(self.ziel(), mk=self.mk)
            ziel_dir = os.path.join(self.tmp, "zurueck")
            r = bb_restore.wiederherstellen(repo, e2["snapshot"], ziel_dir=ziel_dir,
                                            filestore_dir=os.path.join(ziel_dir, "fs"))
        gleich(self, quelle, r["addons"][0]["pfad"])
        gleich(self, fs, os.path.join(ziel_dir, "fs"), ohne=("checklist",))
        self.assertEqual(repo.pruefen(e2["snapshot"], "inhalt", 100)["ergebnis"], "ok")

    def test_falsches_passwort_im_lauf(self):
        R.Repo.anlegen(self.ziel(), REPO, self.mk, "", "zlib", self.wk)
        with mock.patch.dict(os.environ, {"BBACKUP_ZIEL_GEHEIMNIS": "falsch"}):
            e = L.Lauf(self.ftp_job("voll", addons=[self.baum()])).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("fehler", "ziel_anmeldung"))


class TestFtps(FtpFall):
    tls = True

    def test_ftps_mit_geprueftem_zertifikat(self):
        z = self.ziel()
        z.pruefen()
        z.put("config", b"tls")
        self.assertEqual(z.get("config"), b"tls")
        self.assertEqual([n for n, _g in z.list("config")] or ["config"], ["config"])
        for b in ("AUTH", "PBSZ", "PROT"):
            self.assertIn(b, self.srv.befehle)

    def test_unbekanntes_zertifikat_wird_abgelehnt(self):
        with self.assertRaises(P.Endgueltig) as f:
            self.ziel(ca_datei=None).pruefen()
        self.assertIn("certificate", str(f.exception))

    def test_klartext_nur_mit_schalter(self):
        # the default of the target description is TLS; a server without TLS is refused
        ohne = MiniFtp(self.wurzel).start()
        self.addCleanup(ohne.stop)
        z = ftp_ziel.FtpZiel("127.0.0.1", "/repo", "backup", "geheim", port=ohne.port, timeout=5)
        self.assertTrue(z.tls)
        with self.assertRaises(P.BackupFehler):
            z.pruefen()
        self.assertNotIn("PASS", ohne.befehle, "the password is never sent without TLS")


# ---------------------------------------------------------------- SMB

def smb_ersatz(wurzel):
    """Stand-in for the ``smbclient`` interface on a local folder."""
    def lokal(pfad):
        teile = [t for t in pfad.split("\\") if t]
        return os.path.join(wurzel, *teile[1:])       # drop the host, keep the share
    m = types.SimpleNamespace(sitzungen=[])
    m.register_session = lambda host, **kw: m.sitzungen.append((host, kw))
    m.delete_session = lambda host, **kw: m.sitzungen.append(("zu", host))
    m.makedirs = lambda p, exist_ok=False, **kw: os.makedirs(lokal(p), exist_ok=exist_ok)
    m.open_file = lambda p, mode="rb", **kw: open(lokal(p), mode)
    m.replace = lambda a, b, **kw: os.replace(lokal(a), lokal(b))
    m.remove = lambda p, **kw: os.unlink(lokal(p))
    m.stat = lambda p, **kw: os.stat(lokal(p))
    m.scandir = lambda p, **kw: os.scandir(lokal(p))
    return m


class TestSmb(LokalFall):

    def test_ohne_bibliothek_nicht_verfuegbar(self):
        if smb_ziel.VORHANDEN:
            self.skipTest("smbprotocol is installed")
        with self.assertRaises(P.Endgueltig) as f:
            smb_ziel.SmbZiel("server", "freigabe")
        self.assertIn("not available", str(f.exception))
        with self.assertRaises(P.Endgueltig) as f:
            L.ziel_oeffnen({"art": "smb", "host": "server", "freigabe": "backup"})
        self.assertEqual(f.exception.code, "ziel_nicht_erreichbar")

    def test_adapter_gegen_ersatz_schnittstelle(self):
        ersatz = smb_ersatz(self.tmp)
        z = smb_ziel.SmbZiel("server", "backup", "odoo/prod", "u", "p", modul=ersatz)
        self.assertEqual(z.wurzel, "\\\\server\\backup\\odoo\\prod")
        z.pruefen()
        self.assertTrue(ersatz.sitzungen[0][1]["require_signing"])
        self.assertTrue(z.put("config", b"{}"))
        self.assertFalse(z.put("config", b"x"))
        self.assertEqual(z.get("config"), b"{}")
        cid = hashlib.sha256(b"c").hexdigest()
        z.put(chunk_name(cid), b"blob")
        self.assertEqual(list(z.list("chunks/")), [(chunk_name(cid), 4)])
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "backup", "odoo", "prod", "chunks",
                                                    cid[:2], cid)))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "backup", "odoo", "prod", "tmp")), [])
        with self.assertRaises(P.NichtGefunden):
            z.get("keys/fehlt")
        self.assertIsNotNone(z.alter("config"))
        z.delete("config")
        self.assertFalse(z.exists("config"))
        with self.assertRaises(P.Endgueltig):
            smb_ziel.SmbZiel("server", "backup", "../hoch", modul=ersatz)
        # a whole repository on it
        z2 = smb_ziel.SmbZiel("server", "backup", "repo2", modul=ersatz)
        repo = R.Repo.anlegen(z2, REPO, self.mk, "", "zlib", self.wk)
        w = R.Schreiber(repo)
        cid = w.hinzu(b"hello smb")
        w.warten()
        w.schliessen()
        self.assertEqual(R.Repo.oeffnen(z2, mk=self.mk).chunk_lesen(cid), b"hello smb")
        z2.schliessen()
        self.assertEqual(ersatz.sitzungen[-1], ("zu", "server"))


# ---------------------------------------------------------------- bandwidth profile

class TestProfil(unittest.TestCase):
    MONTAG_12_UTC = calendar.timegm((2026, 12, 7, 12, 0, 0))

    def test_lesen(self):
        p = L.profil_lesen("07:00-19:00 512 1-5\n\n# night\n22:00-06:00 0\n0:00-24:00 2048 6,7\n")
        self.assertEqual(p, [{"von": "07:00", "bis": "19:00", "kib_s": 512, "tage": [1, 2, 3, 4, 5]},
                             {"von": "22:00", "bis": "06:00", "kib_s": 0},
                             {"von": "00:00", "bis": "24:00", "kib_s": 2048, "tage": [6, 7]}])
        for falsch in ("7-19 100", "07:00-25:00 1", "07:00-19:00", "07:00-19:00 x", "07:61-08:00 5"):
            with self.assertRaises(ValueError, msg=falsch):
                L.profil_lesen(falsch)
        self.assertEqual(L.profil_lesen(""), [])

    def test_zeitzone_und_fenster(self):
        p = L.profil_lesen("07:00-19:00 512 1-5\n22:00-06:00 0\n00:00-24:00 2048 6,7")
        t = self.MONTAG_12_UTC
        self.assertEqual(L.ortszeit("Europe/Vienna", t), (1, 13 * 60))
        self.assertEqual(L.ortszeit("UTC", t), (1, 12 * 60))
        self.assertEqual(L.ortszeit("Europe/Vienna", calendar.timegm((2026, 7, 6, 12, 0, 0))),
                         (1, 14 * 60), "daylight saving time")
        self.assertEqual(L.ortszeit("Nicht/Vorhanden", t), (1, 12 * 60), "unknown zone: UTC")
        self.assertEqual(L.profil_wert(p, "Europe/Vienna", t), (True, 512))
        self.assertEqual(L.profil_wert(p, "Europe/Vienna", t + 5 * 3600 + 1800), (True, 512))   # 18:30
        self.assertEqual(L.profil_wert(p, "Europe/Vienna", t + 6 * 3600), (False, None))        # 19:00
        self.assertEqual(L.profil_wert(p, "Europe/Vienna", t + 10 * 3600), (True, 0))           # 23:00
        self.assertEqual(L.profil_wert(p, "Europe/Vienna", t + 16 * 3600), (True, 0))           # Tue 05:00
        self.assertEqual(L.profil_wert(p, "Europe/Vienna", t + 5 * 86400), (True, 2048))        # Saturday
        # over midnight with week days: the window belongs to the day it starts on
        nacht = [{"von": "22:00", "bis": "06:00", "tage": [5], "kib_s": 7}]
        self.assertEqual(L.profil_wert(nacht, "UTC", t + 4 * 86400 + 11 * 3600), (True, 7))     # Fri 23:00
        self.assertEqual(L.profil_wert(nacht, "UTC", t + 4 * 86400 + 17 * 3600), (True, 7))     # Sat 05:00
        self.assertEqual(L.profil_wert(nacht, "UTC", t + 5 * 86400 + 11 * 3600), (False, None)) # Sat 23:00

    def test_rate_des_laufs(self):
        tmp = os.environ.get("BBTEST_TMP")
        import tempfile
        z = tempfile.mkdtemp(prefix="bbtest-", dir=tmp)
        self.addCleanup(shutil.rmtree, z, True)
        t = self.MONTAG_12_UTC

        def lauf(**g):
            return L.Lauf({"zustand_dir": z, "grenzen": g})
        self.assertEqual(lauf().drossel_rate(t), 0)
        self.assertEqual(lauf(bandbreite_kib_s=100).drossel_rate(t), 102400)
        profil = L.profil_lesen("07:00-19:00 512\n19:00-07:00 0")
        a = lauf(bandbreite_kib_s=100, bandbreite_profil=profil, zeitzone="Europe/Vienna")
        self.assertEqual(a.drossel_rate(t), 512 * 1024, "inside a window the profile wins")
        self.assertEqual(a.drossel_rate(t + 8 * 3600), 0, "0 in a window = unlimited")
        # the server may be stricter (session value and its own profile, extension E3)
        a.ziel = types.SimpleNamespace(drossel_server=65536, drossel_profil=None, drossel_zeitzone=None)
        self.assertEqual(a.drossel_rate(t), 65536)
        a.ziel.drossel_profil = [{"tage": [1], "von": "00:00", "bis": "24:00", "bytes_je_sekunde": 1 << 20},
                                 {"tage": [2], "von": "00:00", "bis": "24:00", "bytes_je_sekunde": None}]
        a.ziel.drossel_zeitzone = "UTC"
        self.assertEqual(a.drossel_rate(t), 512 * 1024, "minimum of both")
        self.assertEqual(a.drossel_rate(t + 86400 + 8 * 3600), 0)


# ---------------------------------------------------------------- cloud extensions

class ErweiterungFall(CloudFall):

    def setUp(self):
        self.srv = FakeCloud(faehigkeiten=ERWEITERUNGEN).start()
        self.addCleanup(self.srv.stop)
        self.client = CloudClient(self.srv.url, seed=SEED, warten=kein_warten)
        self.addCleanup(self.client.schliessen)
        import tempfile
        import warnings
        warnings.simplefilter("ignore", ResourceWarning)
        self.tmp = tempfile.mkdtemp(prefix="bbtest-", dir=os.environ.get("BBTEST_TMP"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.zustand = os.path.join(self.tmp, "zustand")
        os.makedirs(self.zustand)
        C.datei_schreiben_geheim(os.path.join(self.zustand, "instanz.key"), SEED.hex().encode())
        self.mk = os.urandom(32)
        C.datei_schreiben_geheim(os.path.join(self.zustand, "repo.key"), self.mk.hex().encode())

    def vorbereiten(self, dateien=60, groesse=3000):
        c = self.bereit()
        ziel = CloudZiel(self.srv.url, REPO, client=c, warten=kein_warten).oeffnen()
        self.addCleanup(ziel.schliessen)
        R.Repo.anlegen(ziel, REPO, self.mk, "", "zlib", C.wk_neu())
        self.quelle = os.path.join(self.tmp, "addons")
        os.makedirs(os.path.join(self.quelle, "mod"))
        for i in range(dateien):
            with open(os.path.join(self.quelle, "mod", "f%03d.bin" % i), "wb") as f:
                f.write(os.urandom(groesse))
        return c

    def job(self, art="voll", **grenzen):
        c = self.client
        g = {"pause_mem_mb": 0, "pause_last": 10 ** 6}
        g.update(grenzen)
        return {"art": art, "repo_id": REPO, "plan_id": "22222222-2222-4222-8222-222222222222",
                "plan_name": "t", "zustand_dir": self.zustand, "ohne_prio": True,
                "instanz_id": c.instanz_id,
                "ziel": {"art": "cloud", "url": self.srv.url, "repo_id": REPO,
                         "instanz_id": c.instanz_id, "server_id": "bbs-test-0001"},
                "schluessel": {"mk_datei": os.path.join(self.zustand, "repo.key"),
                               "instanz_datei": os.path.join(self.zustand, "instanz.key")},
                "quellen": {"db": False, "addons": [self.quelle]}, "grenzen": g,
                "pruefung": {"stufe": "inhalt", "prozent": 100},
                "bericht": {"senden": True, "url": self.srv.url, "instanz_id": c.instanz_id,
                            "server_id": "bbs-test-0001", "intervall_stunden": 24}}


class TestCloudErweiterungen(ErweiterungFall):

    def test_stapel_upload(self):
        self.vorbereiten()
        e = L.Lauf(self.job()).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("ok", None), e.get("log"))
        b = e["bericht"]
        self.assertGreaterEqual(b["chunks_neu"], 60)
        einzeln = self.srv.gezaehlt.get("PUT chunks", 0)
        self.assertLess(einzeln, 5, "small chunks travel in batches, not one request each")
        self.assertEqual(len(self.srv.repos[REPO]["chunks"]), b["chunks_gesamt"])
        self.assertEqual(self.srv.berichte[e["lauf_id"]][1]["bewertung"], "ok")
        # a server without the capability gets single uploads from the same client
        self.srv.faehigkeiten = []
        self.client.info_daten = None
        with open(os.path.join(self.quelle, "mod", "neu.bin"), "wb") as f:
            f.write(os.urandom(5000))
        e2 = L.Lauf(self.job("differenz")).ausfuehren()
        self.assertEqual(e2["status"], "ok", e2.get("log"))
        self.assertGreater(self.srv.gezaehlt.get("PUT chunks", 0), einzeln)

    def test_stapel_rahmen_und_einzelfehler(self):
        c = self.vorbereiten(dateien=1)
        ziel = CloudZiel(self.srv.url, REPO, client=c, warten=kein_warten).oeffnen()
        self.addCleanup(ziel.schliessen)
        self.assertEqual(ziel.stapel_grenzen(), (8388608, 256))
        s = C.Schluessel(self.mk, REPO)
        paare = []
        for i in range(3):
            cid, blob = s.blob(b"batch %d" % i * 50, "zlib")
            paare.append((chunk_name(cid), blob))
        self.assertEqual(ziel.put_viele(paare), [True, True, True])
        self.assertEqual(ziel.put_viele(paare), [False, False, False])
        cid, blob = s.blob(b"another one", "keine")
        # the same chunk twice in one batch: the server refuses the frame, the
        # client delivers one by one
        self.assertEqual(ziel.put_viele([(chunk_name(cid), blob), (chunk_name(cid), blob)]),
                         [True, False])
        cid2, blob2 = s.blob(b"damaged on the way", "keine")
        kaputt = blob2[:-1] + bytes([blob2[-1] ^ 1])
        with self.assertRaises(P.Voruebergehend):       # 400 pruefsumme of the single retry
            ziel.put_viele([(chunk_name(cid2), kaputt), paare[0]])
        self.assertNotIn(cid2, self.srv.repos[REPO]["chunks"])
        # read token: no batch upload
        lesen = CloudZiel(self.srv.url, REPO, client=c, zweck="lesen", warten=kein_warten).oeffnen()
        self.addCleanup(lesen.schliessen)
        with self.assertRaises(P.ServerFehler) as f:
            lesen._ruf("POST", "/chunks/stapel", b"x" * 40, "application/octet-stream")
        self.assertEqual(f.exception.server_code, "zweck")

    def test_daten_url_eigene_adresse(self):
        self.vorbereiten(dateien=5)
        url = self.srv.daten_dienst_starten()
        self.client.info_daten = None
        e = L.Lauf(self.job()).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("ok", None), e.get("log"))
        self.assertTrue(e["bericht_gesendet"])
        # the main address no longer serves the data plane: the client used the other one
        status, antwort = self.roh("GET", "/repo/%s/snapshots" % REPO,
                                   kopf={"Authorization": "Bearer " + self.token("lesen")})
        self.assertEqual((status, antwort["code"]), (404, "nicht_gefunden"))
        z = CloudZiel(self.srv.url, REPO, client=self.client, zweck="lesen", warten=kein_warten).oeffnen()
        self.addCleanup(z.schliessen)
        self.assertEqual(z._daten_url, url)
        self.assertEqual(len(z.snapshot_liste()), 1)

    def test_zweitstandort_status_unveraenderlich(self):
        c = self.vorbereiten(dateien=8)
        self.srv.unveraenderlich_tage = 30
        e1 = L.Lauf(self.job()).ausfuehren()
        self.assertEqual(e1["status"], "ok", e1.get("log"))
        z = CloudZiel(self.srv.url, REPO, client=c, zweck="lesen", standort="zweit", warten=kein_warten)
        with self.assertRaises(P.ServerFehler) as f:
            z.oeffnen()
        self.assertEqual(f.exception.server_code, "zweitstandort_fehlt")
        self.srv.zweit_abgleichen(REPO)
        with open(os.path.join(self.quelle, "mod", "spaeter.bin"), "wb") as f:
            f.write(os.urandom(4000))
        time.sleep(1.1)
        e2 = L.Lauf(self.job("differenz")).ausfuehren()
        self.assertEqual(e2["status"], "ok", e2.get("log"))
        haupt = CloudZiel(self.srv.url, REPO, client=c, zweck="lesen", warten=kein_warten).oeffnen()
        self.addCleanup(haupt.schliessen)
        liste = haupt.snapshot_liste()
        self.assertEqual(len(liste), 2)
        self.assertTrue(all(s["unveraenderlich_bis"] > P.zeit_text(time.time() + 29 * 86400) for s in liste))
        st = haupt.status()
        self.assertEqual(st["unveraenderlich"]["tage"], 30)
        self.assertEqual((st["zweitstandort"]["zustand"], st["zweitstandort"]["rueckstand_snapshots"]),
                         ("rueckstand", 1))
        # restore from the second site: it only knows the first snapshot
        zweit = L.ziel_oeffnen(dict(self.job()["ziel"], standort="zweit"), "lesen", SEED,
                               warten=kein_warten)
        self.addCleanup(zweit.schliessen)
        self.assertEqual(zweit.status()["standort"], "zweit")
        repo = R.Repo.oeffnen(zweit, mk=self.mk)
        self.assertEqual([s["snapshot"] for s in repo.snapshots()], [e1["snapshot"]])
        r = bb_restore.wiederherstellen(repo, e1["snapshot"], ziel_dir=os.path.join(self.tmp, "z"))
        self.assertFalse(os.path.exists(os.path.join(r["addons"][0]["pfad"], "mod", "spaeter.bin")))
        self.assertEqual(len(os.listdir(os.path.join(r["addons"][0]["pfad"], "mod"))), 8)
        # writing never goes to the second site
        with self.assertRaises(P.ServerFehler) as f:
            c.sitzung(REPO, "sichern", "zweit")
        self.assertEqual((f.exception.status, f.exception.server_code), (400, "ungueltig"))
        # the same with a restore code (no instance key at all)
        code = self.srv.wcode_erzeugen(c.instanz_id)
        mit_code = L.ziel_oeffnen({"art": "cloud", "url": self.srv.url, "code": code, "repo_id": REPO,
                                   "standort": "zweit"}, "lesen", warten=kein_warten)
        self.addCleanup(mit_code.schliessen)
        self.assertEqual(len(mit_code.snapshot_liste()), 1)
        self.assertEqual(mit_code.status()["standort"], "zweit")

    def test_server_profil_wird_eingehalten(self):
        c = self.vorbereiten(dateien=1)
        self.srv.drossel = {"parallel_max": 1, "bytes_je_sekunde": 4096, "zeitzone": "UTC",
                            "profil": [{"tage": [1, 2, 3, 4, 5, 6, 7], "von": "00:00", "bis": "24:00",
                                        "bytes_je_sekunde": 4096}]}
        ziel = CloudZiel(self.srv.url, REPO, client=c, warten=kein_warten).oeffnen()
        self.addCleanup(ziel.schliessen)
        a = L.Lauf({"zustand_dir": self.zustand, "grenzen": {"bandbreite_kib_s": 100}})
        a.ziel = ziel
        self.assertEqual((ziel.parallel_max, a.drossel_rate()), (1, 4096))


class TestOdooShPortionen(ErweiterungFall):
    """Odoo.sh: short time slices. A run that is cut off continues where it
    stopped, because uploaded chunks are never sent twice."""

    def test_abbruch_und_fortsetzung_in_portionen(self):
        self.vorbereiten(dateien=40, groesse=20000)       # 800 kB that do not compress
        e1 = L.Lauf(self.job(max_stunden=3.0 / 3600, bandbreite_kib_s=120, stapel_mb=1,
                             upload_threads=1)).ausfuehren()
        self.assertEqual((e1["status"], e1["code"]), ("abgebrochen", "zeit_ueberschritten"), e1.get("log"))
        da = len(self.srv.repos[REPO]["chunks"])
        self.assertGreater(da, 3, "the first slice uploaded something")
        self.assertEqual(self.srv.repos[REPO]["snapshots"], {})
        e2 = L.Lauf(self.job(stapel_mb=1)).ausfuehren()
        self.assertEqual((e2["status"], e2["code"]), ("ok", None), e2.get("log"))
        self.assertLessEqual(e2["bericht"]["chunks_neu"], e2["bericht"]["chunks_gesamt"] - da + 1)
        self.assertEqual(len(self.srv.repos[REPO]["snapshots"]), 1)


# ---------------------------------------------------------------- A14: killed run

class TestNeustartFestigkeit(DbFall):
    zeilen = 60000

    def test_a14_kill_und_wiederaufnahme(self):
        """The backup process is killed in the middle (kill -9, as after a host
        crash). Nothing half-written stays behind and the next run of the same
        plan takes over the stale lock, reuses what was uploaded and finishes."""
        job = self.job("voll", bandbreite_kib_s=400)
        p, status, ergebnis = self.prozess(job)
        self.warte_phase(status, "datenbank")
        chunks = os.path.join(self.pfad, "chunks")
        ende = time.monotonic() + 30
        while time.monotonic() < ende and sum(len(f) for _o, _u, f in os.walk(chunks)) < 12:
            time.sleep(0.1)
        vorher = sum(len(f) for _o, _u, f in os.walk(chunks))
        self.assertGreaterEqual(vorher, 12)
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        self.assertFalse(os.path.exists(ergebnis), "a killed run leaves no result")
        self.assertEqual(self.repo().snapshots(), [], "and no snapshot")
        sperre = os.path.join(self.zustand, "plan-%s.lock" % job["plan_id"])
        self.assertTrue(os.path.exists(sperre), "the lock of the dead process is still there")
        self.assertFalse(L.pid_lebt(p.pid))
        ende = time.monotonic() + 30
        while time.monotonic() < ende and self.sitzungen("bbackup%"):
            time.sleep(0.2)
        self.assertEqual(self.sitzungen("bbackup%"), 0, "no orphaned database session")
        for _o, _u, dateien in os.walk(chunks):
            for d in dateien:
                self.assertRegex(d, "^[0-9a-f]{64}$")
        # every chunk that is there is complete (atomic rename): verify the outer checksum
        for o, _u, dateien in os.walk(chunks):
            for d in dateien:
                with open(os.path.join(o, d), "rb") as f:
                    C.aussen_pruefen(f.read())
        e = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("ok", None), e.get("log"))
        b = e["bericht"]
        self.assertLessEqual(b["chunks_neu"], b["chunks_gesamt"] - 8,
                             "chunks of the killed run are reused, not uploaded again")
        self.assertEqual(self.repo().pruefen(e["snapshot"], "inhalt", 100)["ergebnis"], "ok")
        neu = self.db + "_r"
        self.dbs.append(neu)
        bb_restore.wiederherstellen(self.repo(), e["snapshot"], neue_db=neu,
                                    filestore_dir=os.path.join(self.tmp, "fs_r"))
        self.assertEqual(psql(neu, "SELECT count(*), sum(id) FROM daten"),
                         psql(self.db, "SELECT count(*), sum(id) FROM daten"))


# ---------------------------------------------------------------- CLI key / prune

class TestCliSchluesselUndAufbewahrung(LokalFall):

    def cli(self, *arg, env=None):
        u = dict(os.environ, **(env or {}))
        return subprocess.run([sys.executable, CLI] + list(arg), capture_output=True, text=True,
                              env=u, timeout=120, stdin=subprocess.DEVNULL)

    def test_key(self):
        repo = self.anlegen(passphrase="Korrekt Pferd Batterie")
        zustand2 = os.path.join(self.tmp, "anderer-rechner")
        basis = ["key", "--ziel", self.pfad, "--zustand", zustand2]
        r = self.cli(*basis, env={"BBACKUP_SCHLUESSEL": C.wk_text(self.wk)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(repo.schluessel.fingerabdruck, r.stdout)
        self.assertIn(REPO, r.stdout)
        self.assertFalse(os.path.exists(os.path.join(zustand2, "repo-%s.key" % REPO)))
        # typed sloppily: lower case, no dashes
        r = self.cli(*basis, env={"BBACKUP_SCHLUESSEL": C.wk_text(self.wk).lower().replace("-", " ")})
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli(*basis, env={"BBACKUP_SCHLUESSEL": "Korrekt Pferd Batterie"})
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli(*basis, env={"BBACKUP_SCHLUESSEL": "falsche passphrase"})
        self.assertEqual(r.returncode, 3)       # 3 = wrong key or passphrase
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("bbackup:", r.stderr)
        falsch = C.wk_text(C.wk_neu())
        self.assertEqual(self.cli(*basis, env={"BBACKUP_SCHLUESSEL": falsch}).returncode, 3)
        # rebuild the key file on a new machine from the recovery key
        r = self.cli(*basis, "--schluesseldatei-schreiben", env={"BBACKUP_SCHLUESSEL": C.wk_text(self.wk)})
        self.assertEqual(r.returncode, 0, r.stderr)
        datei = os.path.join(zustand2, "repo-%s.key" % REPO)
        self.assertEqual(C.mk_datei_lesen(datei), self.mk)
        self.assertEqual(os.stat(datei).st_mode & 0o777, 0o600)
        self.assertNotIn(self.mk.hex(), r.stdout + r.stderr, "the key itself is never printed")

    def test_prune(self):
        self.anlegen()
        quelle = self.baum(n=6)
        sids = []
        for i in range(4):
            with open(os.path.join(quelle, "mod", "lauf%d.bin" % i), "wb") as f:
                f.write(os.urandom(20000))
            if i:
                os.unlink(os.path.join(quelle, "mod", "lauf%d.bin" % (i - 1)))
            e = self.lauf("voll" if i == 0 else "differenz", addons=[quelle])
            self.assertEqual(e["status"], "ok", e.get("log"))
            sids.append(e["snapshot"])
            time.sleep(1.05)
        os.rename(os.path.join(self.zustand, "repo.key"), os.path.join(self.zustand, "repo-%s.key" % REPO))
        basis = ["prune", "--ziel", self.pfad, "--zustand", self.zustand, "--json", "--letzte", "2",
                 "--taeglich", "0", "--woechentlich", "0", "--monatlich", "0"]
        alt = time.time() - 3 * 86400
        for o, _u, dateien in os.walk(os.path.join(self.pfad, "chunks")):
            for d in dateien:
                os.utime(os.path.join(o, d), (alt, alt))
        vorher = sum(len(f) for _o, _u, f in os.walk(os.path.join(self.pfad, "chunks")))
        # default: dry run, nothing is deleted
        r = self.cli(*basis)
        self.assertEqual(r.returncode, 0, r.stderr)
        import json
        trocken = json.loads(r.stdout)
        self.assertTrue(trocken["trockenlauf"])
        self.assertEqual(sorted(trocken["snapshots_geloescht"]), sorted(sids[:2]))
        self.assertGreaterEqual(trocken["chunks_geloescht"], 2)
        self.assertEqual(len(self.repo().snapshots()), 4)
        self.assertEqual(sum(len(f) for _o, _u, f in os.walk(os.path.join(self.pfad, "chunks"))), vorher)
        # only with the switch
        r = self.cli(*basis, "--ausfuehren")
        self.assertEqual(r.returncode, 0, r.stderr)
        echt = json.loads(r.stdout)
        self.assertFalse(echt["trockenlauf"])
        self.assertEqual(echt["chunks_geloescht"], trocken["chunks_geloescht"])
        self.assertEqual([s["snapshot"] for s in self.repo().snapshots()], sids[2:])
        self.assertEqual(sum(len(f) for _o, _u, f in os.walk(os.path.join(self.pfad, "chunks"))),
                         vorher - echt["chunks_geloescht"])
        for sid in sids[2:]:
            self.assertEqual(self.repo().pruefen(sid, "inhalt", 100)["ergebnis"], "ok")
        # an append-only target refuses
        r = self.cli("prune", "--ziel", self.pfad, "--zustand", self.zustand, "--ausfuehren",
                     "--letzte", "1", "--nur-anhaengen")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(len(self.repo().snapshots()), 2)


# ---------------------------------------------------------------- operating system helpers

class TestSystem(unittest.TestCase):

    def test_start_optionen(self):
        self.assertEqual(S.start_optionen(windows=False), {"start_new_session": True})
        w = S.start_optionen(windows=True)
        self.assertEqual(list(w), ["creationflags"])
        self.assertTrue(w["creationflags"] & 0x00000200, "CREATE_NEW_PROCESS_GROUP")
        self.assertNotIn("preexec_fn", w)

    def test_pid_lebt(self):
        self.assertTrue(S.pid_lebt(os.getpid()))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(S.pid_lebt(p.pid))
        for unsinn in (0, -1, None, "x"):
            self.assertFalse(S.pid_lebt(unsinn))

    def test_gruppe_beenden(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **S.start_optionen())
        S.gruppe_beenden(p)
        self.assertNotEqual(p.wait(10), 0)
        S.gruppe_beenden(p)             # a finished process is left alone

    def test_windows_zweige_ohne_posix_aufrufe(self):
        """The Windows branches must not touch POSIX-only functions. This is a
        static check of the code paths, NOT a run on Windows."""
        with mock.patch.object(S, "WINDOWS", True), \
                mock.patch.object(os, "killpg", side_effect=AssertionError("killpg on Windows")), \
                mock.patch.object(os, "kill", side_effect=AssertionError("os.kill on Windows")), \
                mock.patch.object(S, "_pid_lebt_windows", return_value=True) as lebt, \
                mock.patch.object(S, "_prioritaet_windows", return_value={"windows": "below_normal"}) as prio:
            self.assertTrue(S.pid_lebt(4711))
            lebt.assert_called_once_with(4711)
            self.assertEqual(S.prioritaet_senken(512), {"windows": "below_normal"})
            prio.assert_called_once()
            p = mock.Mock()
            p.poll.return_value = None
            S.gruppe_beenden(p)
            p.terminate.assert_called_once()
            S.gruppe_beenden(p, hart=True)
            p.kill.assert_called_once()
            self.assertEqual(S.kopier_befehl("C:/wal/%f", "%p"), 'copy "C:\\\\wal\\\\%f" "%p"')
        self.assertEqual(S.kopier_befehl("/wal/%f", "%p"), 'cp "/wal/%f" "%p"')

    def test_odoo_sh_erkennung(self):
        with mock.patch.dict(os.environ, {"ODOO_STAGE": "production"}):
            self.assertTrue(S.odoo_sh())
        with mock.patch.dict(os.environ):
            os.environ.pop("ODOO_STAGE", None)
            self.assertFalse(S.odoo_sh())


if __name__ == "__main__":
    unittest.main()
