# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage 2 and 3 on the Odoo side: several targets per plan and the 3-2-1
overview, FTP target, time zone and bandwidth profile, resuming after a
killed run, Odoo.sh mode, point-in-time plan, and
what the Biricon Cloud tells about immutability and the second site.
The runs are real ``bbackup`` processes; nothing leaves 127.0.0.1."""
import base64
import json
import os
import signal
import subprocess
import time
from datetime import datetime, timedelta
from unittest import mock

from odoo import fields, tools
from odoo.exceptions import UserError
from odoo.tests import tagged

from ..lib import bb_lauf as L
from ..lib.ziele import smb as smb_ziel
from ..models import common
from .fake_cloud import ERWEITERUNGEN, FakeCloud
from .mini_ftp import MiniFtp
from .test_odoo import BackupFall

def datenbanken(praefix):
    """Database names with this prefix, asked in a fresh session (the test
    cursor is REPEATABLE READ and would not see databases created meanwhile)."""
    r = subprocess.run(["psql", "-X", "-q", "-A", "-t", "-d", "postgres", "-c",
                        "SELECT datname FROM pg_database ORDER BY 1"],
                       env=tools.misc.exec_pg_environ(), capture_output=True, text=True, check=True)
    return [n for n in r.stdout.split() if n.startswith(praefix)]


@tagged("post_install", "-at_install", "biricon_backup")
class TestMehrereZiele(BackupFall):

    def test_01_zwei_ziele_321_und_erfolgsmeldung(self):
        repo_a, plan = self.einrichten(self.ziel("vor-ort"))
        ziel_b = self.ziel("ausser-haus")
        ziel_b.location = "ausser_haus"
        repo_b, plan_b = self.einrichten(ziel_b)
        plan_b.active = False
        plan.write({"with_filestore": False, "notify_user_ids": [(6, 0, self.verantwortlich.ids)]})
        # 3-2-1 with one local target: original + 1 copy, no off-site copy
        self.assertEqual((plan.rule_copies, plan.rule_offsite, plan.rule_state), (2, False, "teilweise"))
        with self.assertRaises(UserError), self.env.cr.savepoint():
            plan.extra_repository_ids = [(6, 0, repo_a.ids)]        # the main repository again
        plan.invalidate_recordset()
        plan.extra_repository_ids = [(6, 0, repo_b.ids)]
        self.assertEqual((plan.rule_copies, plan.rule_offsite), (3, True))
        # both test folders are on one disk: honestly only one medium besides the original
        self.assertEqual(plan.rule_media, 2)
        self.assertEqual(plan.rule_state, "erfuellt")
        self.assertIn("3", plan.rule_text)
        cloud = self.env["biricon.backup.destination"].new({"type": "cloud"})
        self.assertTrue(cloud.is_offsite)
        self.assertEqual(cloud.medium_key, "cloud")
        # one round: main target first, then the additional one, each its own process
        plan.action_run_now()
        run_a = plan.last_run_id
        self.assertEqual(run_a.repository_id, repo_a)
        self.warte(run_a)
        self.assertEqual((run_a.state, run_a.error_code), ("fertig", False), run_a.log)
        self.assertFalse(plan.last_ok, "the round is not complete before every target is written")
        run_b = self.env["biricon.backup.run"].search([("plan_id", "=", plan.id),
                                                       ("repository_id", "=", repo_b.id)])
        self.assertEqual(len(run_b), 1)
        self.assertEqual((run_b.kind, run_b.chain_failed), ("voll", False))
        self.warte(run_b)
        self.assertEqual((run_b.state, run_b.error_code), ("fertig", False), run_b.log)
        self.assertEqual(plan.last_ok, run_b.finished)
        self.assertEqual(plan.health, "ok")
        self.assertTrue(repo_a.last_snapshot_id and repo_b.last_snapshot_id)
        self.assertNotEqual(repo_a.repo_uid, repo_b.repo_uid)
        erfolg = self.env["mail.message"].search([("model", "=", "biricon.backup.plan"),
                                                  ("res_id", "=", plan.id),
                                                  ("subject", "=", "Backup successful")])
        self.assertEqual(len(erfolg), 1, "one notice per round, not per target")
        self.assertIn("ausser-haus", erfolg.body)
        self.assertEqual(erfolg.notification_ids.res_partner_id, self.verantwortlich.partner_id)
        self.nur_intern(plan)
        # switched off: no notice
        plan.notify_success = False
        plan.action_run_now()
        self.warte(plan.last_run_id)
        zweiter = self.env["biricon.backup.run"].search(
            [("plan_id", "=", plan.id), ("repository_id", "=", repo_b.id)], order="id desc", limit=1)
        self.assertEqual(zweiter.kind, "differenz")
        self.warte(zweiter)
        self.assertEqual(zweiter.state, "fertig", zweiter.log)
        self.assertEqual(self.env["mail.message"].search_count(
            [("model", "=", "biricon.backup.plan"), ("res_id", "=", plan.id),
             ("subject", "=", "Backup successful")]), 1)

    def test_02_ein_ziel_faellt_aus_das_andere_laeuft(self):
        repo_a, plan = self.einrichten(self.ziel("kaputt"))
        repo_b, plan_b = self.einrichten(self.ziel("heil"))
        plan_b.active = False
        plan.write({"with_filestore": False, "extra_repository_ids": [(6, 0, repo_b.ids)],
                    "notify_user_ids": [(6, 0, self.verantwortlich.ids)]})
        os.unlink(os.path.join(repo_a.destination_id.path, "BIRICON-BACKUP"))   # "share not mounted"
        self.env["ir.config_parameter"].sudo().set_param("biricon_backup.versuche", "1")
        plan.action_run_now()
        run_a = plan.last_run_id
        self.warte(run_a)
        self.assertEqual((run_a.state, run_a.error_code), ("fehler", "ziel_nicht_erreichbar"), run_a.log)
        run_b = self.env["biricon.backup.run"].search([("plan_id", "=", plan.id),
                                                       ("repository_id", "=", repo_b.id)])
        self.assertEqual(len(run_b), 1, "one target failing does not stop the others")
        self.assertTrue(run_b.chain_failed)
        self.warte(run_b)
        self.assertEqual(run_b.state, "fertig", run_b.log)
        self.assertTrue(repo_b.last_snapshot_id)
        self.assertFalse(plan.last_ok, "the round as a whole did not succeed")
        self.assertEqual(plan.health, "fehler")
        self.assertEqual(plan.last_run_id, run_a)
        alarm = plan.activity_ids.filtered(lambda a: a.summary == "Backup failed")
        self.assertEqual(len(alarm), 1)
        self.assertIn("kaputt", alarm.note)
        self.nur_intern(plan)


@tagged("post_install", "-at_install", "biricon_backup")
class TestZielFtpSmb(BackupFall):

    def test_ftp_ziel_einrichten_und_sichern(self):
        wurzel = os.path.join(self.tmp, "ftp")
        os.makedirs(wurzel)
        srv = MiniFtp(wurzel).start()
        self.addCleanup(srv.stop)
        Ziel = self.env["biricon.backup.destination"]
        z = Ziel.create({"name": "ftp", "type": "ftp", "host": "127.0.0.1", "port": srv.port,
                         "user": "backup", "secret": "falsch", "path": "/odoo", "tls": False})
        self.assertTrue(Ziel.default_get(["tls"])["tls"], "TLS is the default")
        self.assertNotIn("falsch", z.sudo().secret_enc)
        z.action_check()
        self.assertEqual(z.state, "fehler")
        self.assertIn("login", z.last_error)
        z.secret = "geheim"
        z.action_check()
        self.assertEqual((z.state, z.last_error), ("ok", False))
        self.assertNotIn("geheim", json.dumps(z._beschreibung()), "the job file never holds the password")
        with self.assertRaises(UserError):
            Ziel.create({"name": "x", "type": "ftp", "host": "h", "path": "relativ"})
        repo, plan = self.einrichten(z)
        plan.write({"with_filestore": False})
        plan.action_run_now()
        run = self.warte(plan.last_run_id)
        self.assertEqual((run.state, run.error_code), ("fertig", False), run.log)
        self.assertTrue(os.path.isfile(os.path.join(wurzel, "odoo", "BIRICON-BACKUP")))
        self.assertTrue(os.listdir(os.path.join(wurzel, "odoo", "snapshots")))
        with open(run.job_file) as f:
            self.assertNotIn("geheim", f.read())
        repo.snapshot_ids.unlink()
        repo.action_refresh_snapshots()
        self.assertEqual(len(repo.snapshot_ids), 1)

    def test_smb_ohne_bibliothek(self):
        Ziel = self.env["biricon.backup.destination"]
        with self.assertRaises(UserError):
            Ziel.create({"name": "smb", "type": "smb", "host": "nas"})        # share missing
        z = Ziel.create({"name": "smb", "type": "smb", "host": "nas", "share": "backup", "path": "odoo"})
        self.assertEqual(z._beschreibung()["freigabe"], "backup")
        self.assertEqual(z.smb_available, smb_ziel.VORHANDEN)
        if smb_ziel.VORHANDEN:
            self.skipTest("smbprotocol is installed; the 'not available' path cannot be shown")
        z.action_check()
        self.assertEqual(z.state, "fehler")
        self.assertIn("not available", z.last_error)


@tagged("post_install", "-at_install", "biricon_backup")
class TestPlanOptionen(BackupFall):

    def test_zeitfenster_in_der_zeitzone_des_plans(self):
        _repo, plan = self.einrichten()
        plan.write({"tz": "Europe/Vienna", "window_start": 1.0, "window_end": 3.0})
        winter = datetime(2026, 12, 7, 0, 30)          # 01:30 in Vienna
        self.assertTrue(plan._im_fenster(winter))
        self.assertFalse(plan._im_fenster(winter + timedelta(hours=2)))     # 03:30
        self.assertFalse(plan._im_fenster(datetime(2026, 12, 6, 23, 30)))    # 00:30
        sommer = datetime(2026, 7, 6, 23, 30)          # 01:30 in Vienna (UTC+2)
        self.assertTrue(plan._im_fenster(sommer))
        self.assertFalse(plan._im_fenster(sommer + timedelta(hours=2)))
        plan.tz = "UTC"
        self.assertFalse(plan._im_fenster(winter))
        plan.write({"window_start": 22.0, "window_end": 4.0, "tz": "America/New_York"})   # over midnight
        self.assertTrue(plan._im_fenster(datetime(2026, 12, 7, 4, 0)))       # 23:00 the day before
        self.assertFalse(plan._im_fenster(datetime(2026, 12, 7, 12, 0)))     # 07:00
        # the tick respects it
        plan.write({"tz": "UTC", "window_start": 0.0, "window_end": 0.01, "next_run": fields.Datetime.now()})
        if fields.Datetime.now().hour or fields.Datetime.now().minute:
            self.env["biricon.backup.plan"]._cron_tick()
            self.assertFalse(plan.run_ids, "outside the window nothing starts")

    def test_bandbreitenprofil_und_grenzen(self):
        _repo, plan = self.einrichten()
        with self.assertRaises(UserError) as f, self.env.cr.savepoint():
            plan.bandwidth_profile = "07:00-19:00 512 1-5\nvon 8 bis 9"
        self.assertIn("2", str(f.exception))
        plan.invalidate_recordset()
        plan.write({"bandwidth_profile": "07:00-19:00 512 1-5\n19:00-07:00 0", "tz": "Europe/Vienna",
                    "bandwidth_kib_s": 100})
        g = plan._grenzen()
        self.assertEqual(g["zeitzone"], "Europe/Vienna")
        self.assertEqual(g["bandbreite_profil"][0], {"von": "07:00", "bis": "19:00", "kib_s": 512,
                                                     "tage": [1, 2, 3, 4, 5]})
        self.assertEqual(g["pause_mem_mb"], 50)
        run = self.env["biricon.backup.run"].create({"plan_id": plan.id, "repository_id": plan.repository_id.id,
                                                     "kind": "voll"})
        job = plan._job(run, "voll")
        lauf = L.Lauf(dict(job, zustand_dir=self.tmp))
        montag_mittag = 1796644800 + 12 * 3600 - 1796644800 % 86400     # some day at 12:00 UTC
        tag, _m = L.ortszeit("Europe/Vienna", montag_mittag)
        erwartet = 512 * 1024 if tag <= 5 else 100 * 1024
        self.assertEqual(lauf.drossel_rate(montag_mittag), erwartet)
        self.assertEqual(lauf.drossel_rate(montag_mittag + 10 * 3600), 0)     # 23:00: unlimited
        # memory threshold: a plan field, with the current value next to it
        self.assertGreater(plan.mem_available_mb, 0)
        self.assertIn("pause_mem_mb", plan.fields_get())
        # shortest interval
        with self.assertRaises(UserError), self.env.cr.savepoint():
            plan.write({"interval_type": "minutes", "interval_number": 1})
        plan.invalidate_recordset()
        plan.write({"interval_type": "minutes", "interval_number": 15})
        self.assertEqual(plan._intervall(), timedelta(minutes=15))
        self.assertEqual(plan._intervall_stunden(), 1)

    def test_odoo_sh_modus(self):
        repo, plan = self.einrichten()
        self.assertFalse(plan.odoo_sh)
        param = self.env["ir.config_parameter"].sudo()
        with mock.patch.dict(os.environ, {"ODOO_STAGE": "production"}):
            self.assertTrue(common.odoo_sh(self.env), "detected by the environment of the platform")
        param.set_param("biricon_backup.odoo_sh", "1")
        plan.invalidate_recordset()
        self.assertTrue(plan.odoo_sh)
        with self.assertRaises(UserError) as f:
            plan.action_run_now()
        self.assertIn("Odoo.sh", str(f.exception))
        g = plan._grenzen()
        self.assertLessEqual(g["max_stunden"], 0.2)
        self.assertEqual((g["upload_threads"], g["stapel_mb"], g["speicher_mb"]), (1, 4, 512))
        # a slice that ended is no failure: the next one continues soon, up to the limit
        Run = self.env["biricon.backup.run"]

        def abgebrochen():
            r = Run.create({"plan_id": plan.id, "repository_id": repo.id, "kind": "voll",
                            "state": "abgebrochen", "error_code": "zeit_ueberschritten",
                            "started": fields.Datetime.now(), "finished": fields.Datetime.now()})
            plan._nach_lauf(r, {})
            return r
        plan.retry_count = 10
        abgebrochen()
        self.assertEqual(plan.retry_count, 11)
        self.assertLess(plan.next_run, fields.Datetime.now() + timedelta(minutes=6))
        self.assertFalse(plan.activity_ids)
        plan.retry_count = 24
        abgebrochen()
        self.assertEqual(plan.retry_count, 0, "after the limit it counts as failed")
        param.set_param("biricon_backup.odoo_sh", "0")
        plan.retry_count = 4
        abgebrochen()
        self.assertEqual(plan.retry_count, 0, "outside Odoo.sh the limit stays at four")

    def test_pitr_plan(self):
        repo, _plan = self.einrichten()
        _repo2, plan2 = self.einrichten()
        with self.assertRaises(UserError), self.env.cr.savepoint():
            plan2.write({"repository_id": repo.id, "mode": "pitr"})     # needs a repository of its own
        with self.assertRaises(UserError), self.env.cr.savepoint():
            plan2.write({"mode": "pitr", "extra_repository_ids": [(6, 0, repo.ids)]})
        plan2.invalidate_recordset()
        repo3, pitr = self.einrichten()
        pitr.write({"mode": "pitr", "interval_type": "minutes", "interval_number": 15})
        self.assertRegex(pitr.pitr_slot, r"^bbackup_[0-9a-f]{8}$")
        self.assertEqual(pitr._art(), "pitr_basis", "the first run is a base backup")
        pitr.pitr_base_on = fields.Datetime.now()
        self.assertEqual(pitr._art(), "pitr_wal")
        pitr.pitr_base_on = fields.Datetime.now() - timedelta(days=8)
        self.assertEqual(pitr._art(), "pitr_basis", "a fresh base backup after pitr_base_days")
        with self.assertRaises(UserError):
            pitr.action_pitr_drop_slot()      # only for an archived plan
        aktion = pitr.action_pitr_check()
        self.assertEqual(aktion["tag"], "display_notification")
        self.assertTrue(pitr.pitr_check)
        self.env.cr.execute("SELECT rolreplication OR rolsuper FROM pg_roles WHERE rolname = current_user")
        if self.env.cr.fetchone()[0]:
            self.skipTest("the database user may replicate: not starting a base backup of this cluster "
                          "from a test")
        self.assertIn("REPLICATION", pitr.pitr_check)
        # without the privilege a run ends cleanly and says why
        pitr.pitr_base_on = False
        pitr.action_run_now()
        run = self.warte(pitr.last_run_id)
        self.assertEqual((run.kind, run.state, run.error_code), ("pitr_basis", "fehler", "rechte"), run.log)
        self.assertIn("REPLICATION", run.log)
        self.assertFalse(repo3.snapshot_ids)
        self.assertFalse(pitr.pitr_until)


@tagged("post_install", "-at_install", "biricon_backup")
class TestNeustart(BackupFall):

    def test_a14_kill_und_wiederaufnahme(self):
        """A backup process is killed (host restart, OOM killer). Odoo notices,
        repeats the run by itself and the repeat reuses what was uploaded."""
        repo, plan = self.einrichten()
        plan.write({"bandwidth_kib_s": 300, "notify_user_ids": [(6, 0, self.verantwortlich.ids)]})
        self.env["ir.config_parameter"].sudo().set_param("biricon_backup.stapel_mb", "1")
        plan.action_run_now()
        run = plan.last_run_id
        chunks = os.path.join(repo.destination_id.path, "chunks")
        ende = time.monotonic() + 90
        while time.monotonic() < ende and sum(len(f) for _o, _u, f in os.walk(chunks)) < 10:
            time.sleep(0.2)
        vorher = sum(len(f) for _o, _u, f in os.walk(chunks))
        self.assertGreaterEqual(vorher, 10, L.json_lesen(run._dateien()["status"]))
        self.assertTrue(L.pid_lebt(run.pid))
        os.killpg(run.pid, signal.SIGKILL)
        ende = time.monotonic() + 15
        while time.monotonic() < ende and L.pid_lebt(run.pid):
            time.sleep(0.1)
        self.assertFalse(L.pid_lebt(run.pid))
        self.assertFalse(os.path.exists(run._dateien()["ergebnis"]))
        # Odoo waits 30 s after the last sign of life before it declares the process dead
        run._status_einlesen(run)
        self.assertEqual(run.state, "laeuft")
        st = L.json_lesen(run._dateien()["status"])
        st["heartbeat"] = int(time.time()) - 60
        L.json_schreiben(run._dateien()["status"], st)
        run._status_einlesen(run)
        self.assertEqual((run.state, run.error_code), ("fehler", "prozess_gestorben"))
        self.assertEqual(plan.retry_count, 1)
        self.assertLess(plan.next_run, fields.Datetime.now() + timedelta(minutes=16))
        self.assertFalse(plan.activity_ids, "a killed run is repeated before anybody is alarmed")
        self.assertFalse(repo.snapshot_ids)
        # the repeat: started by the tick, takes over the stale lock, finishes
        plan.write({"next_run": fields.Datetime.now() - timedelta(seconds=1), "bandwidth_kib_s": 0})
        self.env["biricon.backup.plan"]._cron_tick()
        neu = plan.last_run_id
        self.assertNotEqual(neu, run)
        self.warte(neu)
        self.assertEqual((neu.state, neu.error_code), ("fertig", False), neu.log)
        self.assertLessEqual(neu.chunks_new, neu.chunks_total - vorher + 4,
                             "chunks of the killed run are not uploaded again")
        self.assertEqual(plan.retry_count, 0)
        self.assertTrue(plan.last_ok)
        self.assertEqual(plan.health, "ok")
        self.assertEqual(neu.snapshot_id.verify_result, "ok")


@tagged("post_install", "-at_install", "biricon_backup")
class TestCloudStufe2(BackupFall):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = FakeCloud(faehigkeiten=ERWEITERUNGEN).start()
        cls.addClassCleanup(cls.srv.stop)

    def cloud_einrichten(self):
        konto = self.env["biricon.backup.cloud.account"]._konto()
        konto.server_url = self.srv.url
        w = self.env["biricon.backup.cloud.wizard"].create({})
        w.action_register()
        w.action_load_catalogue()
        w.package_id = w.package_ids[0]
        w.write({"accept_terms": True, "b_street": "Street 1", "b_zip": "1010", "b_city": "Vienna",
                 "b_country": "AT", "b_email": "billing@example.com"})
        w.action_order()
        self.srv.freischalten(konto.order_ref)
        w.action_sync()
        ziel = self.env["biricon.backup.destination"].create({"name": "cloud", "type": "cloud"})
        repo, plan = self.einrichten(ziel)
        plan.write({"with_filestore": False, "with_config": False})
        return konto, repo, plan

    def test_stapel_unveraenderlich_zweitstandort(self):
        self.srv.unveraenderlich_tage = 14
        daten_url = self.srv.daten_dienst_starten()
        konto, repo, plan = self.cloud_einrichten()
        plan.action_run_now()
        run = self.warte(plan.last_run_id)
        self.assertEqual((run.state, run.error_code), ("fertig", False), run.log)
        self.assertEqual((run.report_state, run.server_rating), ("gesendet", "ok"))
        self.assertTrue(daten_url)
        self.assertEqual(len(self.srv.repos[repo.repo_uid]["snapshots"]), 1)
        # what the server tells about the repository: roughly with the hourly call ...
        self.srv.zweit_abgleichen(repo.repo_uid)
        self.assertEqual((repo.immutable_days, repo.second_site_state), (0, "keiner"))
        konto.action_sync()
        self.assertEqual((repo.immutable_days, repo.second_site_state), (14, "unbekannt"))
        # ... and in detail through the data plane
        repo.action_refresh_snapshots()
        self.assertEqual(repo.immutable_days, 14)
        self.assertGreater(repo.immutable_until, fields.Datetime.now() + timedelta(days=13))
        self.assertGreater(repo.snapshot_ids.immutable_until, fields.Datetime.now() + timedelta(days=13))
        self.assertEqual((repo.second_site_state, repo.second_site_lag), ("ok", 0))
        self.assertTrue(repo.second_site_synced and repo.status_checked)
        # a second backup that the second site does not have yet
        time.sleep(1.1)
        plan.action_run_now()
        run2 = self.warte(plan.last_run_id)
        self.assertEqual(run2.state, "fertig", run2.log)
        repo.action_refresh_snapshots()
        self.assertEqual((repo.second_site_state, repo.second_site_lag), ("rueckstand", 1))
        # restore from the second site: the wizard hands the choice to the process
        name = "%srz_%s" % (os.environ.get("BBTEST_DB_PREFIX", "bbk_a_u"), os.urandom(3).hex())
        self.dbs.append(name)
        w = self.env["biricon.backup.restore.wizard"].create({
            "repository_id": repo.id, "select_by": "snapshot", "snapshot_id": run.snapshot_id.id,
            "new_db": name, "with_filestore": False, "from_second_site": True})
        aktion = w.action_restore()
        restore = self.env["biricon.backup.run"].browse(aktion["res_id"])
        with open(restore.job_file) as f:
            self.assertEqual(json.load(f)["ziel"]["standort"], "zweit")
        self.warte(restore, 600)
        self.assertEqual((restore.state, restore.error_code), ("fertig", False), restore.log)
        self.assertEqual(datenbanken(name), [name])
        # the newer snapshot is not at the second site: the restore refuses instead of mixing sites
        name2 = name + "b"
        self.dbs.append(name2)
        w2 = self.env["biricon.backup.restore.wizard"].create({
            "repository_id": repo.id, "select_by": "snapshot", "snapshot_id": run2.snapshot_id.id,
            "new_db": name2, "with_filestore": False, "from_second_site": True})
        restore2 = self.env["biricon.backup.run"].browse(w2.action_restore()["res_id"])
        self.warte(restore2, 300)
        self.assertEqual(restore2.state, "fehler", restore2.log)
        self.assertEqual(datenbanken(name2), [])


@tagged("post_install", "-at_install", "biricon_backup")
class TestPlanMeldung(TestCloudStufe2):
    # runs the tests of its parent once more; harmless and fast
    """A changed plan reaches the monitoring at once; the next start respects the time window."""

    def test_naechster_start_und_toleranz(self):
        _konto, _repo, plan = self.cloud_einrichten()
        plan.write({"tz": "UTC", "interval_number": 1, "interval_type": "days", "overdue_hours": 26,
                    "window_start": 0.0, "window_end": 24.0})
        self.assertEqual(plan._toleranz_stunden(), 2, "26 h minus 24 h")
        plan.overdue_hours = 20
        self.assertEqual(plan._toleranz_stunden(), 6, "without a usable setting: a quarter of the interval")
        plan.overdue_hours = 26
        jetzt = fields.Datetime.now()
        anfang = float((jetzt.hour + 3) % 24)
        plan.write({"window_start": anfang, "window_end": (anfang + 2.0) % 24 or 24.0,
                    "next_run": jetzt - timedelta(hours=1)})
        self.assertEqual(plan._toleranz_stunden(), 2, "never less than the width of the window")
        plan.window_end = (anfang + 4.0) % 24 or 24.0
        self.assertEqual(plan._toleranz_stunden(), 4)
        start = plan._naechster_start()
        self.assertTrue(plan._im_fenster(start) and jetzt < start <= jetzt + timedelta(hours=4), start)
        bericht = plan._bericht_teil()
        self.assertEqual(bericht["toleranz_stunden"], 4)
        self.assertIsNotNone(bericht["naechster_lauf"])
        plan.write({"window_start": 0.0, "window_end": 24.0})
        self.assertLessEqual(plan._naechster_start(), fields.Datetime.now() + timedelta(seconds=2))

    def test_planaenderung_wird_gemeldet(self):
        konto, repo, plan = self.cloud_einrichten()
        plan.write({"tz": "UTC", "window_start": 0.0, "window_end": 24.0})
        self.assertEqual(plan._plan_melden(), 0, "a plan that never ran is not known to the centre")
        plan.last_run_id = self.env["biricon.backup.run"].create({
            "plan_id": plan.id, "repository_id": repo.id, "kind": "voll", "state": "fertig"})
        self.srv.plan_meldungen.clear()
        self.assertEqual(plan._plan_melden(), 1)
        erste = self.srv.plan_meldungen[-1]
        self.assertEqual((erste["plan_id"], erste["intervall_stunden"], erste["aktiv"], erste["ueberwachung"]),
                         (plan.plan_uid, plan._intervall_stunden(), True, True))
        self.assertEqual(plan._plan_melden(), 0, "unchanged: nothing is sent again")
        plan.write({"window_start": 1.0, "window_end": 5.0})
        self.assertEqual(plan._plan_melden(), 1)
        self.assertEqual(self.srv.plan_meldungen[-1]["toleranz_stunden"], 4)
        plan.write({"suspended_until": fields.Datetime.now() + timedelta(days=2)})
        self.assertEqual(plan._plan_melden(), 1)
        self.assertFalse(self.srv.plan_meldungen[-1]["aktiv"], "a paused plan is not watched")
        plan.write({"suspended_until": False})
        self.assertEqual(plan._plan_melden(), 1)
        self.assertTrue(self.srv.plan_meldungen[-1]["aktiv"])
        plan.write({"active": False})
        self.assertEqual(plan._plan_melden(), 1)
        self.assertFalse(self.srv.plan_meldungen[-1]["aktiv"])
        cron = self.env.ref("biricon_backup.cron_tick")
        self.assertTrue(cron.sudo().active)
