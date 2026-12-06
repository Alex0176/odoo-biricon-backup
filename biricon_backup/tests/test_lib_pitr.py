# SPDX-License-Identifier: AGPL-3.0-or-later
"""Point-in-time recovery against an OWN PostgreSQL cluster (``initdb`` into a
temporary folder, own port, 127.0.0.1 only).  Skipped when the server
programs (initdb, pg_ctl, pg_basebackup, pg_receivewal) are not found.
No Odoo, nothing touches another PostgreSQL server."""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lib import bb_crypto as C, bb_pitr, bb_proto as P, bb_repo as R, bb_lauf as L
    from lib.ziele.lokal import LokalZiel
else:
    from ..lib import bb_crypto as C, bb_pitr, bb_proto as P, bb_repo as R, bb_lauf as L
    from ..lib.ziele.lokal import LokalZiel

MODUL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(MODUL, "cli", "bbackup.py")
REPO = "0f8fad5b-d9cb-469f-a165-70867728950e"


def _werkzeug(name):
    try:
        return bb_pitr.werkzeug(name)
    except P.BackupFehler:
        return None


WERKZEUGE = {n: _werkzeug(n) for n in ("initdb", "pg_ctl", "pg_basebackup", "pg_receivewal",
                                       "pg_verifybackup", "psql")}


def freier_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@unittest.skipUnless(all(WERKZEUGE[n] for n in ("initdb", "pg_ctl", "pg_basebackup", "pg_receivewal")),
                     "PostgreSQL server programs not available")
class TestPitr(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="bbpitr-", dir=os.environ.get("BBTEST_TMP"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.daten = os.path.join(cls.tmp, "cluster")
        cls.port = freier_port()
        subprocess.run([WERKZEUGE["initdb"], "-D", cls.daten, "-U", "bbtest", "--auth=trust",
                        "-E", "UTF8", "--locale=C"], check=True, capture_output=True)
        with open(os.path.join(cls.daten, "postgresql.conf"), "a") as f:
            f.write("\nport = %d\nlisten_addresses = '127.0.0.1'\nunix_socket_directories = ''\n"
                    "wal_level = replica\nmax_wal_senders = 4\nmax_replication_slots = 4\n"
                    "shared_buffers = 32MB\nfsync = off\nmax_connections = 20\n" % cls.port)
        subprocess.run([WERKZEUGE["pg_ctl"], "-D", cls.daten, "-w", "-l",
                        os.path.join(cls.tmp, "cluster.log"), "start"], check=True, capture_output=True)
        cls.addClassCleanup(cls.stoppen, cls.daten)
        cls.umgebung = {"PGHOST": "127.0.0.1", "PGPORT": str(cls.port), "PGUSER": "bbtest",
                        "PGDATABASE": "postgres"}
        cls.sql("CREATE TABLE zeitreise (i int PRIMARY KEY, marke text, z timestamptz DEFAULT clock_timestamp())")
        cls.sql("CREATE ROLE ohne_recht LOGIN")

    @staticmethod
    def stoppen(daten):
        subprocess.run([WERKZEUGE["pg_ctl"], "-D", daten, "-m", "immediate", "-w", "stop"],
                       capture_output=True)

    @classmethod
    def sql(cls, text, port=None, db="postgres"):
        env = dict(os.environ, **cls.umgebung)
        if port:
            env["PGPORT"] = str(port)
        r = subprocess.run([WERKZEUGE["psql"], "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1",
                            "-d", db, "-c", text], capture_output=True, text=True, env=env, timeout=60)
        if r.returncode != 0:
            raise AssertionError(r.stderr)
        return r.stdout.strip()

    def setUp(self):
        self.arbeit = tempfile.mkdtemp(prefix="lauf-", dir=self.tmp)
        self.pfad = os.path.join(self.arbeit, "repo")
        self.zustand = os.path.join(self.arbeit, "zustand")
        os.makedirs(self.zustand)
        self.mk, self.seed = os.urandom(32), P.schluessel_neu()
        C.datei_schreiben_geheim(os.path.join(self.zustand, "repo-%s.key" % REPO), self.mk.hex().encode())
        C.datei_schreiben_geheim(os.path.join(self.zustand, "instanz.key"), self.seed.hex().encode())
        R.Repo.anlegen(LokalZiel(self.pfad, fsync=False), REPO, self.mk, "", "zlib", C.wk_neu())
        self.slot = "bbt_" + os.urandom(4).hex()
        self.addCleanup(self.slot_weg)
        p = mock.patch.dict(os.environ, self.umgebung)
        p.start()
        self.addCleanup(p.stop)

    def slot_weg(self):
        bb_pitr.slot_entfernen(self.slot, dict(os.environ, **self.umgebung))

    def repo(self):
        return R.Repo.oeffnen(LokalZiel(self.pfad, fsync=False), mk=self.mk)

    def job(self, art):
        return {"art": art, "repo_id": REPO, "plan_id": "33333333-3333-4333-8333-333333333333",
                "zustand_dir": self.zustand, "ohne_prio": True, "db": "postgres",
                "ziel": {"art": "lokal", "pfad": self.pfad},
                "schluessel": {"mk_datei": os.path.join(self.zustand, "repo-%s.key" % REPO),
                               "instanz_datei": os.path.join(self.zustand, "instanz.key")},
                "pitr": {"slot": self.slot},
                "grenzen": {"pause_mem_mb": 0, "pause_last": 10 ** 6, "reserve_prozent": 0, "reserve_mb": 50}}

    def lauf(self, art):
        e = L.Lauf(self.job(art)).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("ok", None), e.get("log"))
        return e

    def starten(self, daten):
        """Start a restored cluster on its own port and wait for the promotion."""
        port = freier_port()
        with open(os.path.join(daten, "postgresql.conf"), "a") as f:
            f.write("\nport = %d\n" % port)
        r = subprocess.run([WERKZEUGE["pg_ctl"], "-D", daten, "-w", "-t", "120", "-l",
                            os.path.join(daten, "start.log"), "start"], capture_output=True, text=True)
        self.addCleanup(self.stoppen, daten)
        if r.returncode != 0:
            with open(os.path.join(daten, "start.log")) as f:
                self.fail(f.read()[-3000:])
        ende = time.monotonic() + 60
        while time.monotonic() < ende:
            if self.sql("SELECT pg_is_in_recovery()", port) == "f":
                return port
            time.sleep(0.3)
        self.fail("the restored cluster did not finish recovery")

    def test_voraussetzungen(self):
        v = bb_pitr.voraussetzungen(dict(os.environ))
        self.assertEqual((v["ok"], v["gruende"], v["wal_level"]), (True, [], "replica"))
        ohne = dict(os.environ, PGUSER="ohne_recht")
        v = bb_pitr.voraussetzungen(ohne)
        self.assertEqual((v["ok"], v["gruende"]), (False, ["kein_replikationsrecht"]))
        with self.assertRaises(P.Endgueltig) as f:
            bb_pitr.voraussetzungen_pruefen(ohne)
        self.assertEqual(f.exception.code, "rechte")
        self.assertIn("REPLICATION", str(f.exception))
        v = bb_pitr.voraussetzungen(dict(os.environ, PGPORT="1"))
        self.assertEqual(v["gruende"], ["nicht_erreichbar"])
        # a run without the privilege ends cleanly, nothing is written
        with mock.patch.dict(os.environ, {"PGUSER": "ohne_recht"}):
            e = L.Lauf(self.job("pitr_basis")).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("fehler", "rechte"))
        self.assertIn("REPLICATION", " ".join(e["log"]))
        self.assertEqual(self.repo().snapshots(), [])
        # a WAL run without a base backup says so
        e = L.Lauf(self.job("pitr_wal")).ausfuehren()
        self.assertEqual(e["status"], "fehler")
        self.assertIn("no base backup", " ".join(e["log"]))

    def test_basis_wal_und_wiederherstellung_auf_zeitpunkt(self):
        self.sql("TRUNCATE zeitreise; INSERT INTO zeitreise (i, marke) SELECT g, 'a' FROM generate_series(1, 2000) g")
        e_basis = self.lauf("pitr_basis")
        self.assertEqual(e_basis["art"], "voll")
        self.assertEqual(e_basis["pitr"]["basis"], e_basis["snapshot"])
        self.sql("INSERT INTO zeitreise (i, marke) SELECT g, 'b' FROM generate_series(2001, 3000) g")
        time.sleep(1.2)
        zeitpunkt = self.sql("SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')")
        time.sleep(1.2)
        self.sql("INSERT INTO zeitreise (i, marke) SELECT g, 'c' FROM generate_series(3001, 3500) g")
        e_wal1 = self.lauf("pitr_wal")
        self.assertEqual(e_wal1["art"], "differenz")
        self.assertEqual(e_wal1["pitr"]["basis"], e_basis["snapshot"])
        # a full segment and more data: the next WAL run stores the finished segment
        self.sql("SELECT pg_switch_wal()")
        self.sql("INSERT INTO zeitreise (i, marke) SELECT g, 'd' FROM generate_series(3501, 3600) g")
        e_wal2 = self.lauf("pitr_wal")
        self.assertGreaterEqual(e_wal2["pitr"]["wal_segmente"], 2)
        self.assertLess(e_wal2["bericht"]["bytes_neu"], e_basis["bericht"]["bytes_neu"],
                        "a WAL run stores only the new WAL, not the base backup again")
        self.assertGreater(e_wal2["bericht"]["bytes_dedup"], 0)
        repo = self.repo()
        self.assertEqual(len(repo.snapshots()), 3)
        for e in (e_basis, e_wal1, e_wal2):
            self.assertEqual(repo.pruefen(e["snapshot"], "inhalt", 100)["ergebnis"], "ok")
        # finished segments were removed locally, the newest file stays
        lokal = os.listdir(os.path.join(self.zustand, "wal-%s" % self.slot))
        self.assertEqual(len([n for n in lokal if len(n) in (24, 32)]), 1, lokal)
        m = repo.manifest(e_wal2["snapshot"])
        self.assertEqual(m["teile"]["pitr"]["basis"]["snapshot"], e_basis["snapshot"])
        self.assertIsNone(bb_pitr.wal_luecke(list(repo.index_lesen(m["teile"]["pitr"]["wal"]["index"]))))

        # 1. to the point in time between 'b' and 'c'
        ziel = os.path.join(self.arbeit, "zeitpunkt")
        r = bb_pitr.wiederherstellen(repo, ziel, zeit=zeitpunkt)
        self.assertEqual((r["zeit"], r["hinweis"]), (zeitpunkt, None))
        self.assertIn(r["snapshot"], (e_wal1["snapshot"], e_wal2["snapshot"]))
        self.assertEqual(os.stat(ziel).st_mode & 0o777, 0o700)
        if WERKZEUGE["pg_verifybackup"]:
            v = subprocess.run([WERKZEUGE["pg_verifybackup"], "-n", "-i", "postgresql.auto.conf",
                                "-i", "recovery.signal", "-i", "postgresql.conf", ziel],
                               capture_output=True, text=True)
            self.assertEqual(v.returncode, 0, v.stderr)
        port = self.starten(ziel)
        self.assertEqual(self.sql("SELECT marke, count(*) FROM zeitreise GROUP BY 1 ORDER BY 1", port),
                         "a|2000\nb|1000", "state of exactly that moment: 'c' and 'd' did not exist yet")
        self.assertEqual(self.sql("SELECT max(z) <= '%s'::timestamptz + interval '1 second' FROM zeitreise"
                                  % zeitpunkt, port), "t")
        # the copy is writable (promoted) and independent of the original
        self.sql("INSERT INTO zeitreise (i, marke) VALUES (99999, 'kopie')", port)
        self.assertEqual(self.sql("SELECT count(*) FROM zeitreise WHERE i = 99999"), "0")

        # 2. to the end of the saved WAL (via the command line tool, as in an emergency)
        ziel2 = os.path.join(self.arbeit, "ende")
        cli = subprocess.run([sys.executable, CLI, "pitr", "restore", "--ziel", self.pfad,
                              "--zustand", self.zustand, "--zielordner", ziel2],
                             capture_output=True, text=True, timeout=300)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertIn("pg_ctl -D", cli.stdout)
        port2 = self.starten(ziel2)
        self.assertEqual(self.sql("SELECT marke, count(*) FROM zeitreise GROUP BY 1 ORDER BY 1", port2),
                         "a|2000\nb|1000\nc|500\nd|100")

        # 3. limits of the time axis
        with self.assertRaises(P.NichtGefunden) as f:
            bb_pitr.wiederherstellen(repo, os.path.join(self.arbeit, "x"), zeit="2020-01-01T00:00:00Z")
        self.assertIn("earliest", str(f.exception))
        sid, _m, hinweis = bb_pitr.snapshot_fuer_zeit(repo, "2099-01-01T00:00:00Z")
        self.assertEqual(sid, e_wal2["snapshot"])
        self.assertIn("recovery stops there", hinweis)
        with self.assertRaises(P.Endgueltig):
            bb_pitr.wiederherstellen(repo, ziel2)       # never into an existing folder
        with self.assertRaises(P.Endgueltig):
            bb_pitr.zeit_normal("gestern")
        self.assertEqual(bb_pitr.zeit_normal("2026-12-05 14:30"), "2026-12-05T14:30:00Z")

    def test_neue_basis_und_cli(self):
        self.sql("TRUNCATE zeitreise")
        basis = ["--ziel", self.pfad, "--zustand", self.zustand, "--slot", self.slot, "--json",
                 "--pause-last", "1000000", "--pause-mem", "0", "--reserve-prozent", "0",
                 "--reserve-mb", "50"]

        def cli(*arg):
            return subprocess.run([sys.executable, CLI, "pitr"] + list(arg), capture_output=True,
                                  text=True, timeout=300)
        r = cli("check", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        import json
        self.assertTrue(json.loads(r.stdout)["ok"])
        r = cli("base", *basis)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        e1 = json.loads(r.stdout)
        self.sql("INSERT INTO zeitreise (i, marke) VALUES (1, 'x')")
        self.sql("SELECT pg_switch_wal()")
        r = cli("wal", *basis)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = cli("base", *basis)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        e3 = json.loads(r.stdout)
        repo = self.repo()
        m3 = repo.manifest(e3["snapshot"])
        self.assertEqual(m3["teile"]["pitr"]["basis"]["snapshot"], e3["snapshot"])
        erste = repo.manifest(e1["snapshot"])["teile"]["pitr"]["wal"]["erstes"]
        self.assertGreater(m3["teile"]["pitr"]["wal"]["erstes"], erste,
                           "the WAL list of a new base backup starts again")
        self.assertLess(e3["bericht"]["bytes_neu"], e1["bericht"]["bytes_neu"] // 2,
                        "an almost unchanged cluster deduplicates against the first base backup")
        # the slot can be dropped again (otherwise the server keeps WAL for ever)
        self.assertEqual(self.sql("SELECT count(*) FROM pg_replication_slots WHERE slot_name = '%s'"
                                  % self.slot), "1")
        r = cli("drop-slot", "--slot", self.slot)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.sql("SELECT count(*) FROM pg_replication_slots WHERE slot_name = '%s'"
                                  % self.slot), "0")

    def test_wal_luecke(self):
        def e(name, groesse=16 * 1024 * 1024):
            return {"p": name, "s": groesse, "c": []}
        self.assertIsNone(bb_pitr.wal_luecke([e("000000010000000000000003"), e("000000010000000000000004"),
                                              e("000000010000000000000005.partial")]))
        self.assertEqual(bb_pitr.wal_luecke([e("000000010000000000000003"), e("000000010000000000000005")]),
                         "000000010000000000000005")
        self.assertIsNone(bb_pitr.wal_luecke([e("0000000100000000000000FF"), e("000000010000000100000000")]))
        self.assertIsNone(bb_pitr.wal_luecke([e("000000010000000000000003"), e("00000002.history", 40),
                                              e("000000020000000000000003")]), "new timeline")


if __name__ == "__main__":
    unittest.main()
