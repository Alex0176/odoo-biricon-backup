# SPDX-License-Identifier: AGPL-3.0-or-later
"""Database stream, consistency with the filestore, neutralised restore and
the non-blocking guards (acceptance criteria A5-A14, scaled down).

Needs a PostgreSQL server reachable through the environment and the right to
create databases; otherwise the tests are skipped.  Every test uses its own
small database with the prefix ``BBTEST_DB_PREFIX`` (default ``bbk_a_u``)
and drops it afterwards.  No Odoo.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lib import bb_crypto as C, bb_proto as P, bb_repo as R, bb_lauf as L, bb_restore
    from lib import bb_quelle as Q
    from lib.ziele.lokal import LokalZiel
else:
    from ..lib import bb_crypto as C, bb_proto as P, bb_repo as R, bb_lauf as L, bb_restore
    from ..lib import bb_quelle as Q
    from ..lib.ziele.lokal import LokalZiel

MODUL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(MODUL, "cli", "bbackup.py")
PRAEFIX = os.environ.get("BBTEST_DB_PREFIX", "bbk_a_u")
REPO = "0f8fad5b-d9cb-469f-a165-70867728950e"


def psql(db, sql, check=True):
    r = subprocess.run(["psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-d", db, "-c", sql],
                       capture_output=True, text=True, timeout=300)
    if check and r.returncode != 0:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


def pg_da():
    if not all(shutil.which(w) for w in ("psql", "pg_dump", "pg_restore", "createdb", "dropdb")):
        return False
    try:
        r = subprocess.run(["psql", "-X", "-A", "-t", "-d", "postgres", "-c",
                            "SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user"],
                           capture_output=True, text=True, timeout=15)
        return r.returncode == 0 and r.stdout.strip() == "t"
    except (OSError, subprocess.SubprocessError):
        return False


SCHEMA = """
CREATE TABLE ir_config_parameter (id serial PRIMARY KEY, key text UNIQUE, value text);
INSERT INTO ir_config_parameter (key, value) VALUES
  ('database.uuid', '6f1e7a0c-1111-4222-8333-444455556666'), ('database.secret', 'old-secret'),
  ('web.base.url', 'https://prod.example.com'), ('web.base.url.freeze', 'True');
CREATE TABLE ir_module_module (id serial PRIMARY KEY, name text, state text, latest_version text);
INSERT INTO ir_module_module (name, state, latest_version) VALUES
  ('base', 'installed', '19.0.1.3'), ('mail', 'installed', '19.0.1.19'), ('sale', 'uninstalled', NULL);
CREATE TABLE ir_mail_server (id serial PRIMARY KEY, name text, active boolean, smtp_user text, smtp_pass text);
INSERT INTO ir_mail_server (name, active, smtp_user, smtp_pass) VALUES ('out', true, 'u', 'p');
CREATE TABLE ir_cron (id serial PRIMARY KEY, name text, active boolean);
INSERT INTO ir_cron (name, active) VALUES ('autovacuum', true), ('send mails', true), ('fetch', true);
CREATE TABLE ir_model_data (id serial PRIMARY KEY, module text, name text, res_id int);
INSERT INTO ir_model_data (module, name, res_id) VALUES ('base', 'autovacuum_job', 1);
CREATE TABLE fetchmail_server (id serial PRIMARY KEY, active boolean);
INSERT INTO fetchmail_server (active) VALUES (true);
CREATE TABLE ir_attachment (id serial PRIMARY KEY, name text, store_fname text, checksum text, file_size int);
CREATE TABLE res_users (id serial PRIMARY KEY, login text);
INSERT INTO res_users (login) VALUES ('admin');
CREATE TABLE daten AS SELECT g AS id, md5(g::text) AS a, md5((g * 7)::text) || md5((g * 13)::text) AS b
  FROM generate_series(1, %(zeilen)d) g;
ALTER TABLE daten ADD PRIMARY KEY (id);
CREATE TABLE klein (id serial PRIMARY KEY, v text);
INSERT INTO klein (v) SELECT md5(g::text) FROM generate_series(1, 500) g;
"""


@unittest.skipUnless(pg_da(), "PostgreSQL with CREATEDB not available")
class DbFall(unittest.TestCase):
    zeilen = 20000

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bbtest-", dir=os.environ.get("BBTEST_TMP"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = "%s%s" % (PRAEFIX, os.urandom(4).hex())
        self.dbs = [self.db]
        self.addCleanup(self.aufraeumen)
        subprocess.run(["createdb", self.db], check=True)
        psql(self.db, SCHEMA % {"zeilen": self.zeilen})
        self.fs = os.path.join(self.tmp, "filestore")
        self.anhaenge(0, 20)
        self.pfad = os.path.join(self.tmp, "repo")
        self.zustand = os.path.join(self.tmp, "zustand")
        os.makedirs(self.zustand)
        self.mk, self.seed = os.urandom(32), P.schluessel_neu()
        C.datei_schreiben_geheim(os.path.join(self.zustand, "repo.key"), self.mk.hex().encode())
        C.datei_schreiben_geheim(os.path.join(self.zustand, "instanz.key"), self.seed.hex().encode())
        R.Repo.anlegen(LokalZiel(self.pfad, fsync=False), REPO, self.mk,
                       P.db_kennung("6f1e7a0c-1111-4222-8333-444455556666"), "zlib", C.wk_neu())

    def aufraeumen(self):
        for db in self.dbs:
            subprocess.run(["dropdb", "--if-exists", "--force", db], capture_output=True)

    def anhaenge(self, von, bis):
        sql = []
        for i in range(von, bis):
            d = (b"attachment %d " % i) * (5 + 97 * i)
            h = hashlib.sha1(d).hexdigest()
            os.makedirs(os.path.join(self.fs, h[:2]), exist_ok=True)
            with open(os.path.join(self.fs, h[:2], h), "wb") as f:
                f.write(d)
            sql.append("INSERT INTO ir_attachment (name, store_fname, checksum, file_size) "
                       "VALUES ('a%d', '%s/%s', '%s', %d);" % (i, h[:2], h, h, len(d)))
        psql(self.db, "".join(sql))

    def job(self, art="differenz", **grenzen):
        # stapel_mb 1: the small test dump must feel the back pressure of the upload limit
        g = {"pause_mem_mb": 0, "pause_last": 10 ** 6, "reserve_prozent": 0, "reserve_mb": 50,
             "stapel_mb": 1}
        g.update(grenzen)
        return {"art": art, "repo_id": REPO, "db": self.db, "lauf_id": P.neue_uuid(),
                "plan_id": "11111111-1111-4111-8111-111111111111", "zustand_dir": self.zustand,
                "ohne_prio": True, "ziel": {"art": "lokal", "pfad": self.pfad},
                "schluessel": {"mk_datei": os.path.join(self.zustand, "repo.key"),
                               "instanz_datei": os.path.join(self.zustand, "instanz.key")},
                "quellen": {"db": True, "filestore": self.fs}, "grenzen": g,
                "manifest": {"odoo_version": "19.0"},
                "pruefung": {"stufe": "inhalt", "prozent": 100}}

    def repo(self):
        return R.Repo.oeffnen(LokalZiel(self.pfad, fsync=False), mk=self.mk)

    def sitzungen(self, muster="bbackup%"):
        return int(psql("postgres", "SELECT count(*) FROM pg_stat_activity WHERE datname = '%s' "
                        "AND application_name LIKE '%s'" % (self.db, muster)))

    def prozess(self, job):
        """Start the run as its own process, like Odoo does."""
        pfad = os.path.join(self.zustand, "job-%s.json" % job["lauf_id"])
        L.json_schreiben(pfad, job)
        p = subprocess.Popen([sys.executable, CLI, "run", "--job", pfad], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        basis = os.path.join(self.zustand, "jobs", job["lauf_id"])
        return p, basis + ".status.json", basis + ".ergebnis.json"

    def warte_phase(self, status_datei, phase, sekunden=60):
        ende = time.monotonic() + sekunden
        while time.monotonic() < ende:
            st = L.json_lesen(status_datei) or {}
            if st.get("phase") == phase:
                return st
            if st.get("phase") == "fertig":
                self.fail("run finished before phase %s" % phase)
            time.sleep(0.1)
        self.fail("phase %s not reached" % phase)


class TestDbSicherung(DbFall):

    def test_voll_differenz_restore_neutralisiert(self):
        e1 = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual((e1["status"], e1["code"]), ("ok", None), e1["log"])
        b1 = e1["bericht"]
        self.assertEqual((b1["db"]["format"], b1["db"]["pg_dump_exit"], b1["db"]["tabellen"]),
                         ("strom", 0, 10))
        self.assertEqual((b1["filestore"]["dateien"], b1["filestore"]["fehlend"]), (20, 0))
        # change a little, back up again
        psql(self.db, "INSERT INTO klein (v) VALUES ('neu'); UPDATE res_users SET login = 'chef'")
        self.anhaenge(20, 23)
        time.sleep(1.1)
        e2 = L.Lauf(self.job("differenz")).ausfuehren()
        self.assertEqual((e2["status"], e2["art"]), ("ok", "differenz"), e2["log"])
        b2 = e2["bericht"]
        self.assertEqual((b2["filestore"]["dateien"], b2["filestore"]["neu"]), (23, 3))
        self.assertLess(b2["chunks_neu"], b2["chunks_gesamt"] / 2)       # most chunks were reused
        self.assertGreater(b2["bytes_dedup"], b2["bytes_logisch"] / 2)
        repo = self.repo()
        m = repo.manifest(e2["snapshot"])
        self.assertEqual(m["module"], {"base": "19.0.1.3", "mail": "19.0.1.19"})
        self.assertEqual(m["quelle"]["db_uuid"], "6f1e7a0c-1111-4222-8333-444455556666")
        self.assertEqual((m["quelle"]["encoding"], m["quelle"]["odoo_version"]), ("UTF8", "19.0"))
        self.assertEqual(m["teile"]["db"]["sha256"] != repo.manifest(e1["snapshot"])["teile"]["db"]["sha256"], True)
        # restore the FIRST state as a neutralised test copy
        neu = self.db + "_r"
        self.dbs.append(neu)
        aus = os.path.join(self.tmp, "aus")
        r = bb_restore.wiederherstellen(repo, e1["snapshot"], neue_db=neu, ziel_dir=aus, test=True,
                                        zusatz_sql=["UPDATE klein SET v = 'neutral' WHERE id = 1"],
                                        platz=False)
        # row counts per table as in the source at that time
        self.assertEqual(psql(neu, "SELECT count(*) FROM daten"), str(self.zeilen))
        self.assertEqual(psql(neu, "SELECT count(*) FROM klein"), "500")
        self.assertEqual(psql(neu, "SELECT login FROM res_users"), "admin")
        self.assertEqual(psql(neu, "SELECT count(*) FROM ir_attachment"), "20")
        self.assertEqual(psql(neu, "SELECT md5(string_agg(a || b, '' ORDER BY id)) FROM daten"),
                         psql(self.db, "SELECT md5(string_agg(a || b, '' ORDER BY id)) FROM daten"))
        # SHA-1 of ALL attachments
        for name in psql(neu, "SELECT store_fname FROM ir_attachment").splitlines():
            with open(os.path.join(r["filestore"]["pfad"], name), "rb") as f:
                self.assertEqual(hashlib.sha1(f.read()).hexdigest(), os.path.basename(name))
        # neutralised before anything could load it
        self.assertEqual(psql(neu, "SELECT count(*) FROM ir_mail_server WHERE active"), "0")
        self.assertEqual(psql(neu, "SELECT smtp_pass IS NULL FROM ir_mail_server"), "t")
        self.assertEqual(psql(neu, "SELECT string_agg(name, ',') FROM ir_cron WHERE active"), "autovacuum")
        self.assertEqual(psql(neu, "SELECT count(*) FROM fetchmail_server WHERE active"), "0")
        self.assertEqual(psql(neu, "SELECT v FROM klein WHERE id = 1"), "neutral")      # module SQL ran
        par = dict(z.split("|") for z in psql(neu, "SELECT key, value FROM ir_config_parameter").splitlines())
        self.assertEqual(par["database.is_neutralized"], "true")
        self.assertEqual(par["biricon_backup.neutralisiert"], "1")
        self.assertEqual(par["web.base.url"], "")
        self.assertNotIn("web.base.url.freeze", par)
        self.assertNotEqual(par["database.uuid"], "6f1e7a0c-1111-4222-8333-444455556666")
        self.assertNotEqual(par["database.secret"], "old-secret")
        # the source was never touched
        self.assertEqual(psql(self.db, "SELECT count(*) FROM ir_mail_server WHERE active"), "1")
        self.assertEqual(psql(self.db, "SELECT count(*) FROM ir_cron WHERE active"), "3")
        # restore never overwrites an existing database
        with self.assertRaises(P.Endgueltig):
            bb_restore.wiederherstellen(repo, e1["snapshot"], neue_db=self.db, platz=False)
        with self.assertRaises(P.Endgueltig):
            bb_restore.wiederherstellen(repo, e1["snapshot"], neue_db=neu, platz=False)
        # a neutralised copy must never write into the repository of the original
        j = self.job("differenz")
        j["db"] = neu
        e = L.Lauf(j).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("fehler", "fremde_datenbank"))
        # nor a database with another identity
        psql(neu, "DELETE FROM ir_config_parameter WHERE key = 'biricon_backup.neutralisiert'")
        e = L.Lauf(j).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("fehler", "fremde_datenbank"))
        self.assertEqual(len(repo.snapshots()), 2)

    def test_konsistenz_fehlende_datei(self):
        """An attachment row without its file is reported, never silently lost."""
        psql(self.db, "INSERT INTO ir_attachment (name, store_fname) VALUES ('weg', 'ab/%s')" % ("ab" + "0" * 38))
        e = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual(e["status"], "warnung", e["log"])
        self.assertEqual(e["bericht"]["filestore"]["fehlend"], 1)
        m = self.repo().manifest(e["snapshot"])
        self.assertEqual(m["teile"]["filestore"]["fehlend"], ["ab/ab" + "0" * 38])
        self.assertNotIn("ab" + "0" * 38, json.dumps(e["bericht"]))      # the report tells no names

    def test_neue_anhaenge_nach_schnappschuss_schaden_nicht(self):
        """Files that are not referenced by the snapshot are not part of it."""
        d = b"orphan, not in the database"
        h = hashlib.sha1(d).hexdigest()
        os.makedirs(os.path.join(self.fs, h[:2]), exist_ok=True)
        with open(os.path.join(self.fs, h[:2], h), "wb") as f:
            f.write(d)
        e = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual(e["bericht"]["filestore"]["dateien"], 20)

    def test_tabellendaten_auslassen(self):
        j = self.job("voll")
        j["quellen"]["ohne_daten"] = ["daten", "bad;pattern"]
        e = L.Lauf(j).ausfuehren()
        self.assertEqual(e["status"], "ok", e["log"])
        neu = self.db + "_r"
        self.dbs.append(neu)
        bb_restore.wiederherstellen(self.repo(), e["snapshot"], neue_db=neu, platz=False)
        self.assertEqual(psql(neu, "SELECT count(*) FROM daten"), "0")
        self.assertEqual(psql(neu, "SELECT count(*) FROM klein"), "500")

    def test_cli_restore_ersetzen(self):
        e = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual(e["status"], "ok", e["log"])
        ziel_db = self.db + "_x"
        self.dbs.append(ziel_db)
        subprocess.run(["createdb", ziel_db], check=True)
        psql(ziel_db, "CREATE TABLE alt (id int)")
        basis = [sys.executable, CLI, "restore", "--ziel", self.pfad, "--zustand", self.zustand,
                 "--schluesseldatei", os.path.join(self.zustand, "repo.key"), "--db", ziel_db,
                 "--teile", "db"]
        r = subprocess.run(basis, capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 2)                    # exists: refused without --ersetzen
        r = subprocess.run(basis + ["--ersetzen", "--test"], capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(psql(ziel_db, "SELECT count(*) FROM daten"), str(self.zeilen))
        alt = psql("postgres", "SELECT datname FROM pg_database WHERE datname LIKE '%s_alt_%%'" % ziel_db)
        self.assertTrue(alt)                                 # the old one was renamed, not dropped
        self.dbs.append(alt)
        self.assertEqual(psql(alt, "SELECT count(*) FROM alt"), "0")
        self.assertEqual(psql(ziel_db, "SELECT count(*) FROM ir_cron WHERE active"), "1")


class TestWaechter(DbFall):
    """Guards. The dump is slowed down by the upload limit (back pressure)."""
    zeilen = 60000          # about 7 MiB of stream

    def test_a10_kein_start_bei_modul_update(self):
        psql(self.db, "UPDATE ir_module_module SET state = 'to upgrade' WHERE name = 'mail'")
        e = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual((e["status"], e["code"]), ("abgebrochen", "modul_update_laeuft"))
        self.assertEqual(self.repo().snapshots(), [])
        self.assertEqual(self.sitzungen(), 0)
        psql(self.db, "UPDATE ir_module_module SET state = 'installed'")
        # a session holding ACCESS EXCLUSIVE (running DDL) blocks the start as well
        ddl = subprocess.Popen(["psql", "-X", "-q", "-d", self.db, "-c",
                                "BEGIN; LOCK TABLE klein IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(8); COMMIT;"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.5)
            e = L.Lauf(self.job("voll")).ausfuehren()
            self.assertEqual((e["status"], e["code"]), ("abgebrochen", "modul_update_laeuft"))
        finally:
            ddl.wait()
        e = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual(e["status"], "ok", e["log"])

    def test_a8_a9_schreiben_laeuft_ddl_bricht_dump_ab(self):
        wartezeit = int(os.environ.get("BBTEST_DDL_WARTEZEIT", "4"))
        p, status, ergebnis = self.prozess(self.job("voll", bandbreite_kib_s=150, ddl_wartezeit_s=wartezeit,
                                                    waechter_s=1))
        self.warte_phase(status, "datenbank")
        time.sleep(1.0)
        # A8: ordinary writes are never blocked by the dump
        laengste = 0.0
        for i in range(15):
            t = time.monotonic()
            psql(self.db, "INSERT INTO klein (v) VALUES ('w%d'); UPDATE daten SET a = 'x' WHERE id = %d; "
                 "DELETE FROM klein WHERE id = %d" % (i, i + 1, i + 1))
            laengste = max(laengste, time.monotonic() - t)
        self.assertLess(laengste, 2.0)
        self.assertEqual(psql(self.db, "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                              "AND datname = current_database()"), "0")
        self.assertIsNone(p.poll(), "dump ended too early for the DDL test")
        # A9: DDL waits at most ddl_wartezeit_s (+ guard interval), then the dump gives way
        t = time.monotonic()
        psql(self.db, "ALTER TABLE daten ADD COLUMN neu integer")
        ddl_dauer = time.monotonic() - t
        self.assertLess(ddl_dauer, wartezeit + 10)
        self.assertEqual(p.wait(60), 3)
        e = L.json_lesen(ergebnis)
        self.assertEqual((e["status"], e["code"]), ("abgebrochen", "ddl_wartet"), e["log"])
        self.assertEqual(self.repo().snapshots(), [])
        self.assertTrue(Q.warte_bis(lambda: self.sitzungen() == 0, 30))
        print("\n    A9: ALTER TABLE waited %.1f s (ddl_wartezeit_s=%d); A8: longest write %.2f s"
              % (ddl_dauer, wartezeit, laengste), file=sys.stderr)
        # the retry succeeds and re-uses what was uploaded before the abort
        e2 = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual(e2["status"], "ok", e2["log"])
        self.assertLess(e2["bericht"]["chunks_neu"], e2["bericht"]["chunks_gesamt"])

    def test_waechter_kennt_den_namen_und_zerstoert_den_schnappschuss_nie(self):
        """The guard may tick before pg_dump has started: the name of the dump is fixed with the run,
        and even a failing guard query must leave the snapshot transaction alone."""
        lauf = L.Lauf(self.job("voll"))
        self.assertTrue(lauf.dump_name.startswith("bbackup-dump-") and len(lauf.dump_name) > 13)
        s = Q.PgSitzung(self.db)
        try:
            s.schnappschuss()
            self.assertEqual(s.wartende([lauf.dump_name]), 0)
            with self.assertRaises(P.BackupFehler):
                s.wartende([])                      # no name: refused, not guessed
            echt = s.wert
            s.wert = lambda sql: echt("SELECT no_such_column_xyz") if "pg_blocking_pids" in sql else echt(sql)
            with self.assertRaises(P.BackupFehler):
                s.wartende([lauf.dump_name])
            s.wert = echt
            self.assertEqual(s.wert("SELECT count(*) FROM klein"), "500", "the snapshot transaction survived")
            self.assertEqual(s.wartende([lauf.dump_name]), 0)
        finally:
            s.schliessen()

    def test_stichprobe_zaehlt_keine_tabellen_die_die_neutralisierung_leert(self):
        """A neutralised test copy has no push devices: counting them would fail every restore test."""
        psql(self.db, "CREATE TABLE mail_push_device (id serial PRIMARY KEY, v text); "
                      "INSERT INTO mail_push_device (v) VALUES ('a'), ('b')")
        s = Q.PgSitzung(self.db)
        try:
            s.schnappschuss()
            namen = [e["t"] for e in Q.zeilen_stichprobe(s, (), hoechstens=200)]
        finally:
            s.schliessen()
        self.assertTrue(namen)
        self.assertNotIn("mail_push_device", namen)

    def test_a13_hoechstdauer(self):
        p, status, ergebnis = self.prozess(self.job("voll", bandbreite_kib_s=100, max_stunden=6.0 / 3600))
        self.assertEqual(p.wait(90), 3)
        e = L.json_lesen(ergebnis)
        self.assertEqual((e["status"], e["code"]), ("abgebrochen", "zeit_ueberschritten"), e["log"])
        self.assertTrue(Q.warte_bis(lambda: self.sitzungen() == 0, 30), "orphaned database session")
        self.assertFalse(os.path.exists(os.path.join(self.zustand, "laeuft")))

    def test_a11_lastpause(self):
        pause = os.path.join(self.zustand, "pause")
        p, status, ergebnis = self.prozess(self.job("voll", bandbreite_kib_s=300, last_s=2))
        self.warte_phase(status, "datenbank")
        open(pause, "w").close()                    # threshold torn artificially
        t = time.monotonic()
        self.assertTrue(Q.warte_bis(lambda: (L.json_lesen(status) or {}).get("pause"), 15),
                        "no pause within 15 s")
        bis_pause = time.monotonic() - t
        time.sleep(1.5)
        a = L.json_lesen(status)["bytes_done"]
        time.sleep(3)
        self.assertEqual(L.json_lesen(status)["bytes_done"], a)      # reading stopped
        self.assertIsNone(p.poll())
        os.unlink(pause)
        self.assertEqual(p.wait(120), 0)
        e = L.json_lesen(ergebnis)
        self.assertEqual(e["status"], "ok", e["log"])
        self.assertGreaterEqual(e["pause_s"], 3)
        self.assertEqual(e["bericht"]["ressourcen"]["pause_s"], e["pause_s"])
        print("\n    A11: reading stopped %.1f s after the threshold was torn" % bis_pause, file=sys.stderr)

    def test_a11_abbruch_nach_langer_pause(self):
        open(os.path.join(self.zustand, "pause"), "w").close()
        j = self.job("voll", max_pause_min=0.1, last_s=1)
        e = L.Lauf(j).ausfuehren()                  # before the start: no start at all
        self.assertEqual((e["status"], e["code"]), ("abgebrochen", "last_zu_hoch"))
        os.unlink(os.path.join(self.zustand, "pause"))
        j = self.job("voll", max_pause_min=0.1, last_s=1, bandbreite_kib_s=200)
        p, status, ergebnis = self.prozess(j)
        self.warte_phase(status, "datenbank")
        open(os.path.join(self.zustand, "pause"), "w").close()
        self.assertEqual(p.wait(60), 3)
        e = L.json_lesen(ergebnis)
        self.assertEqual((e["status"], e["code"]), ("abgebrochen", "last_zu_hoch"), e["log"])
        self.assertTrue(Q.warte_bis(lambda: self.sitzungen() == 0, 30))

    def test_a5_a6_a7_prioritaet_speicher_platz(self):
        j = self.job("voll", bandbreite_kib_s=250)
        del j["ohne_prio"]
        p, status, ergebnis = self.prozess(j)
        self.warte_phase(status, "datenbank")
        time.sleep(1)

        def stat(pid):
            with open("/proc/%d/stat" % pid) as f:
                return f.read().rsplit(")", 1)[1].split()

        def io_klasse(pid):
            return subprocess.run(["ionice", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        kinder = []
        for eintrag in os.listdir("/proc"):
            if eintrag.isdigit():
                try:
                    with open("/proc/%s/cmdline" % eintrag, "rb") as f:
                        cmd = f.read()
                    with open("/proc/%s/environ" % eintrag, "rb") as f:
                        umg = f.read()
                except OSError:
                    continue
                if b"pg_dump" in cmd.split(b"\0")[0] and ("bbackup-dump-%s" % j["lauf_id"][:8]).encode() in umg:
                    kinder.append(int(eintrag))
        self.assertEqual(len(kinder), 1, "pg_dump child not found")
        for pid in (p.pid, kinder[0]):
            self.assertEqual(stat(pid)[16], "19", "nice of %d" % pid)           # field 19 = nice
            if shutil.which("ionice"):
                self.assertIn("idle", io_klasse(pid))
        with open("/proc/%d/oom_score_adj" % p.pid) as f:
            self.assertEqual(f.read().strip(), "500")
        # sample memory and temporary disk space while it runs
        rss_max = platz_max = 0
        arbeit = os.path.join(self.zustand, "work")
        while p.poll() is None:
            rss = 0
            for pid in (p.pid, kinder[0]):
                try:
                    with open("/proc/%d/status" % pid) as f:
                        for z in f:
                            if z.startswith("VmRSS:"):
                                rss += int(z.split()[1])
                except OSError:
                    pass
            rss_max = max(rss_max, rss)
            platz = 0
            for ordner, _u, namen in os.walk(arbeit):
                for n in namen:
                    try:
                        platz += os.path.getsize(os.path.join(ordner, n))
                    except OSError:
                        pass
            platz_max = max(platz_max, platz)
            time.sleep(0.2)
        e = L.json_lesen(ergebnis)
        self.assertEqual(e["status"], "ok", e["log"])
        self.assertEqual((e["prio"]["nice"], e["prio"]["ionice"]), (19, "idle"))
        self.assertLess(rss_max / 1024.0, 300)
        self.assertLess(platz_max, 200 * 1024 * 1024)
        print("\n    A5: peak RSS run+pg_dump %.0f MiB (small test data); A6: temp space %d bytes; "
              "A7: nice 19 / idle on both" % (rss_max / 1024.0, platz_max), file=sys.stderr)

    def test_a14_lauf_ueberlebt_den_starter(self):
        """The process that started the run dies (Odoo restart): the run goes on."""
        j = self.job("voll", bandbreite_kib_s=400)
        pfad = os.path.join(self.zustand, "job.json")
        L.json_schreiben(pfad, j)
        starter = ("import subprocess, sys; "
                   "p = subprocess.Popen([sys.executable, %r, 'run', '--job', %r], start_new_session=True, "
                   "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                   "print(p.pid)" % (CLI, pfad))
        r = subprocess.run([sys.executable, "-c", starter], capture_output=True, text=True, timeout=30)
        pid = int(r.stdout.strip())                 # the starter is gone now
        basis = os.path.join(self.zustand, "jobs", j["lauf_id"])
        self.warte_phase(basis + ".status.json", "datenbank")
        self.assertTrue(L.pid_lebt(pid))
        self.assertTrue(Q.warte_bis(lambda: os.path.exists(basis + ".ergebnis.json"), 120))
        self.assertTrue(Q.warte_bis(lambda: not L.pid_lebt(pid), 20))
        e = L.json_lesen(basis + ".ergebnis.json")
        self.assertEqual(e["status"], "ok", e["log"])
        self.assertEqual(self.repo().pruefen(e["snapshot"], "inhalt", 100)["ergebnis"], "ok")

    def test_prozess_gestorben_hinterlaesst_nichts(self):
        """SIGKILL in the middle: no database session stays, the next run works."""
        p, status, ergebnis = self.prozess(self.job("voll", bandbreite_kib_s=150))
        self.warte_phase(status, "datenbank")
        time.sleep(1)
        p.kill()
        p.wait()
        self.assertTrue(Q.warte_bis(lambda: self.sitzungen() == 0, 30), "orphaned database session")
        self.assertFalse(os.path.exists(ergebnis))
        e = L.Lauf(self.job("voll")).ausfuehren()   # the stale lock of the dead process is taken over
        self.assertEqual(e["status"], "ok", e["log"])


if __name__ == "__main__":
    unittest.main()
