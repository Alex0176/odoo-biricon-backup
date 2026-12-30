# SPDX-License-Identifier: AGPL-3.0-or-later
"""Odoo side: wizards, starting runs as processes, crons, rights, cloud
wizard against the stand-in server.  The runs are real ``bbackup`` processes
that dump this (small) test database; nothing leaves 127.0.0.1."""
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import zipfile
from datetime import timedelta
from unittest.mock import patch

import psycopg2.errors

from odoo import fields, tools
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged
from odoo.tools import file_open, mute_logger

from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from ..models import common
from .fake_cloud import FakeCloud


class BackupFall(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="bbodoo-", dir=os.environ.get("BBTEST_TMP"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        # the tests compare English texts: do not depend on the language of the database or its users
        cls.env["res.lang"]._activate_lang("en_US")
        cls.env.user.lang = "en_US"
        cls.env = cls.env(context=dict(cls.env.context, lang="en_US"))
        param = cls.env["ir.config_parameter"].sudo()
        # the test host is nearly full and busy: reserves and the systemd variant are tested on purpose only
        param.set_param("biricon_backup.reserve_prozent", "0.5")
        param.set_param("biricon_backup.reserve_mb", "200")
        param.set_param("biricon_backup.systemd_run", "0")
        cls.zustand = common.zustand_dir(cls.env)
        cls.addClassCleanup(shutil.rmtree, cls.zustand, True)
        cls.dbs = []
        cls.verantwortlich = new_test_user(cls.env, "bb_admin_%s" % cls.__name__.lower(),
                                           groups="biricon_backup.group_backup_manager")
        cls.addClassCleanup(cls._dbs_loeschen)

    @classmethod
    def _dbs_loeschen(cls):
        env = tools.misc.exec_pg_environ()
        for db in cls.dbs:
            subprocess.run(["dropdb", "--if-exists", "--force", db], env=env, capture_output=True)
            shutil.rmtree(tools.config.filestore(db), True)

    def ziel(self, name=None):
        name = name or "t-%s" % os.urandom(4).hex()
        return self.env["biricon.backup.destination"].create({
            "name": name, "type": "lokal", "path": os.path.join(self.tmp, name), "allow_same_disk": True})

    def einrichten(self, ziel=None, bestaetigen=True, **mehr):
        """Setup wizard up to a confirmed repository; returns (repository, plan)."""
        w = self.env["biricon.backup.setup.wizard"].create(dict(
            {"destination_id": (ziel or self.ziel()).id, "name": "repo"}, **mehr))
        w.action_create()
        if bestaetigen:
            w.confirm_input = "-".join(w.recovery_key.split("-")[-2:]).lower()
            w.action_confirm()
        repo = w.repository_id
        plan = repo.plan_ids[:1]
        if plan:
            plan.write({"with_addons": True, "addons_paths": common.MODUL_PFAD, "addons_auto": False,
                        "pause_mem_mb": 50,
                        "pause_load": 10000, "verify_percent": 100})
        return repo, plan

    def nur_intern(self, plan):
        """Alarms are internal: no mail or notification to anybody but the users chosen on the plan."""
        erlaubt = plan.notify_user_ids.partner_id
        self.env.flush_all()
        mails = self.env["mail.mail"].sudo().search([("model", "=", "biricon.backup.plan")])
        self.assertFalse(mails.recipient_ids - erlaubt)
        self.assertFalse([m for m in mails if m.email_to])
        nachrichten = self.env["mail.message"].sudo().search(
            [("model", "=", "biricon.backup.plan"), ("res_id", "=", plan.id)])
        self.assertFalse(nachrichten.notification_ids.res_partner_id - erlaubt)
        self.assertFalse(nachrichten.filtered(lambda m: m.subtype_id and not m.subtype_id.internal
                                              and m.message_type == "comment"))

    def warte(self, run, sekunden=240):
        """Wait for the detached process, then let Odoo read its result."""
        ergebnis = run._dateien()["ergebnis"]
        ende = time.monotonic() + sekunden
        while time.monotonic() < ende:
            erg = L.json_lesen(ergebnis)
            if erg and (run.report_state != "offen" or "bericht_gesendet" in erg or not L.pid_lebt(run.pid)):
                break
            time.sleep(0.3)
        else:
            self.fail("run did not finish: %s" % (L.json_lesen(run._dateien()["status"]),))
        while L.pid_lebt(run.pid) and time.monotonic() < ende:
            time.sleep(0.1)
        run._status_einlesen(run)
        return run


@tagged("post_install", "-at_install", "biricon_backup")
class TestEinrichtungUndLauf(BackupFall):

    def test_01_einrichten_sichern_wiederherstellen(self):
        ziel = self.ziel()
        ziel.action_check()
        self.assertEqual(ziel.state, "ok")
        self.assertGreater(ziel.free_bytes, 0)
        w = self.env["biricon.backup.setup.wizard"].create({
            "destination_id": ziel.id, "name": "main", "passphrase": "a long passphrase",
            "passphrase2": "a long passphrase"})
        w.action_create()
        repo = w.repository_id
        self.assertEqual((w.step, repo.state, repo.recovery_confirmed), ("schluessel", "bereit", False))
        self.assertRegex(w.recovery_key, r"^([0-9A-Z]{5}-){10}[0-9A-Z]{5}$")
        self.assertTrue(repo.passphrase_slot)
        # the recovery key is not stored in the clear, the passphrase not at all
        self.assertNotIn(w.recovery_key, w.recovery_enc)
        self.assertFalse(w.passphrase)
        # key files: outside the database, mode 0600
        datei = common.repo_datei(self.env, repo.repo_uid)
        self.assertEqual(oct(os.stat(datei).st_mode & 0o777), "0o600")
        self.assertTrue(datei.startswith(tools.config["data_dir"]))
        # no plan runs before the recovery key is confirmed
        plan = self.env["biricon.backup.plan"].create({"name": "p", "repository_id": repo.id})
        self.assertFalse(plan.repository_ready)
        with self.assertRaises(UserError):
            plan.action_run_now()
        w.confirm_input = "AAAAA-AAAAA"
        with self.assertRaises(UserError):
            w.action_confirm()
        w.confirm_input = " ".join(w.recovery_key.split("-")[-2:]).lower()
        schluessel = w.recovery_key
        w.action_confirm()
        self.assertEqual((w.step, repo.recovery_confirmed), ("fertig", True))
        self.assertFalse(w.recovery_enc)                    # shown once, then gone
        self.assertTrue(plan.repository_ready)
        self.assertEqual(len(repo.plan_ids), 1)             # a plan existed: none created on top
        plan.write({"addons_paths": common.MODUL_PFAD, "pause_mem_mb": 50, "pause_load": 10000,
                    "verify_percent": 100, "notify_user_ids": [(4, self.env.user.id)]})

        # --- first run: the button only creates the job and returns
        t = time.monotonic()
        plan.action_run_now()
        dauer_start = time.monotonic() - t
        run = plan.last_run_id
        self.assertLess(dauer_start, 2.0)
        self.assertEqual((run.state, run.kind, run.variant), ("laeuft", "voll", "popen"))
        self.assertTrue(plan.running)
        with self.assertRaises(UserError):                  # no second run of the same plan
            plan.action_run_now()
        job = L.json_lesen(run.job_file)
        self.assertEqual(oct(os.stat(run.job_file).st_mode & 0o777), "0o600")
        text = json.dumps(job)
        for geheim in (tools.config["db_password"] or "", tools.config["admin_passwd"] or ""):
            if geheim:
                self.assertNotIn(str(geheim), text)         # database access only through the environment
        self.warte(run)
        self.assertEqual((run.state, run.error_code), ("fertig", False), run.log)
        self.assertEqual(run.progress, 100)
        self.assertGreater(run.bytes_logical, 1000000)
        self.assertEqual(run.chunks_new, run.chunks_total)
        self.assertIn("inhalt: ok", run.verify_result)
        snap = run.snapshot_id
        self.assertEqual((snap.kind, snap.verify_result, snap.verify_level), ("voll", "ok", "inhalt"))
        self.assertEqual((plan.last_ok, plan.health, repo.last_snapshot_id), (run.finished, "ok", snap))
        self.assertFalse(os.path.exists(os.path.join(self.zustand, "laeuft")))

        # --- second run: difference, most of it deduplicated
        plan.action_run_now()
        run2 = self.warte(plan.last_run_id)
        self.assertEqual((run2.state, run2.kind), ("fertig", "differenz"), run2.log)
        self.assertLess(run2.chunks_new, run2.chunks_total / 2)
        self.assertGreater(run2.dedup_percent, 50)
        self.assertEqual(plan.success_rate, 100.0)
        print("\n    Odoo test database: full %d B logical / %d B stored; difference %d of %d chunks new, "
              "%.1f %% deduplicated; start of a run took %.2f s"
              % (run.bytes_logical, run.bytes_new, run2.chunks_new, run2.chunks_total,
                 run2.dedup_percent, dauer_start))

        # --- snapshot list from the target, choose by date
        juengster = run2.snapshot_id.snapshot_uid
        repo.snapshot_ids.unlink()
        repo.action_refresh_snapshots()
        self.assertEqual(len(repo.snapshot_ids), 2)
        rw = self.env["biricon.backup.restore.wizard"].create({"repository_id": repo.id})
        self.assertEqual(rw.chosen_id.snapshot_uid, juengster)
        rw.write({"select_by": "datum", "date": fields.Date.today() - timedelta(days=3)})
        self.assertFalse(rw.chosen_id)
        with self.assertRaises(UserError):
            rw.action_restore()
        rw.write({"select_by": "datum", "date": fields.Date.today() + timedelta(days=1)})
        self.assertTrue(rw.chosen_id)
        erster = repo.snapshot_ids.sorted("stand")[0]
        rw.write({"select_by": "snapshot", "snapshot_id": erster.id})
        self.assertEqual(rw.chosen_id, erster)

        # --- restore: never over the running database
        rw.new_db = self.env.cr.dbname
        with self.assertRaises(UserError):
            rw.action_restore()
        rw.new_db = "postgres"
        with self.assertRaises(UserError):
            rw.action_restore()
        rw.new_db = "Bad Name"
        with self.assertRaises(UserError):
            rw.action_restore()
        neu = "bbk_a_r_%s" % os.urandom(3).hex()
        self.dbs.append(neu)
        rw.write({"new_db": neu, "mode": "umzug"})
        with self.assertRaises(UserError):                  # move needs the second confirmation
            rw.action_restore()
        rw.write({"mode": "test", "with_addons": True})
        aktion = rw.action_restore()
        rrun = self.env["biricon.backup.run"].browse(aktion["res_id"])
        self.assertEqual((rrun.kind, rrun.report_state), ("restore", "nicht_noetig"))
        self.warte(rrun, 400)
        self.assertEqual((rrun.state, rrun.restore_db), ("fertig", neu), rrun.log)

        def sql(abfrage):
            r = subprocess.run(["psql", "-X", "-q", "-A", "-t", "-d", neu, "-c", abfrage],
                               env=tools.misc.exec_pg_environ(), capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip()
        # same modules as the manifest says, users exist, attachments match their SHA-1
        self.env.cr.execute("SELECT count(*) FROM ir_module_module WHERE state = 'installed'")
        self.assertEqual(sql("SELECT count(*) FROM ir_module_module WHERE state = 'installed'"),
                         str(self.env.cr.fetchone()[0]))
        self.assertGreater(int(sql("SELECT count(*) FROM res_users")), 0)
        import hashlib
        namen = sql("SELECT DISTINCT store_fname FROM ir_attachment WHERE store_fname IS NOT NULL").splitlines()
        self.assertTrue(namen)
        for name in namen:
            with open(os.path.join(tools.config.filestore(neu), name), "rb") as f:
                self.assertEqual(hashlib.sha1(f.read()).hexdigest(), os.path.basename(name))
        # neutralised: crons, mail servers, our own identity
        self.assertEqual(sql("SELECT count(*) FROM ir_cron WHERE active AND id NOT IN (SELECT res_id FROM "
                             "ir_model_data WHERE module = 'base' AND name = 'autovacuum_job')"), "0")
        self.assertEqual(sql("SELECT count(*) FROM ir_mail_server WHERE active"), "0")
        self.assertEqual(sql("SELECT value FROM ir_config_parameter WHERE key = 'database.is_neutralized'"), "true")
        self.assertEqual(sql("SELECT value FROM ir_config_parameter WHERE key = 'biricon_backup.neutralisiert'"), "1")
        self.assertNotEqual(sql("SELECT value FROM ir_config_parameter WHERE key = 'database.uuid'"),
                            self.env["ir.config_parameter"].sudo().get_param("database.uuid"))
        # addons and the blanked configuration went into a separate folder, not over running code
        ordner = os.path.join(self.zustand, "restore", neu)
        self.assertTrue(os.path.isfile(os.path.join(ordner, "addons", "biricon_backup", "__manifest__.py")))
        with open(os.path.join(ordner, "odoo.conf.wiederhergestellt")) as f:
            werte = dict(z.split("=", 1) for z in f.read().splitlines() if "=" in z)
        geschwaerzt = {k.strip(): v.strip() for k, v in werte.items() if "passw" in k}
        self.assertTrue(geschwaerzt)
        self.assertEqual(set(geschwaerzt.values()) - {"False", ""}, {"********"})   # never the real values

        # --- keys: check the recovery key against the slot, add a passphrase
        kw = self.env["biricon.backup.key.wizard"].create({"repository_id": repo.id, "key_input": "wrong"})
        with self.assertRaises(UserError):
            kw.action_apply()
        kw.key_input = schluessel
        kw.action_apply()
        self.assertTrue(kw.result)
        self.assertFalse(kw.key_input)
        kw.write({"key_input": "a long passphrase"})
        kw.action_apply()
        kw.write({"mode": "passphrase", "passphrase": "another long one", "passphrase2": "another long one"})
        kw.action_apply()
        self.assertEqual(sorted(os.listdir(os.path.join(ziel.path, "keys"))),
                         ["passphrase-1", "passphrase-2", "wiederherstellung"])

        # --- verification job and retention job go the same way
        # (since 19.0.2 such runs no longer replace the last BACKUP run of the plan: its health
        # shows the last backup, not the last verification or clean-up)
        Run = self.env["biricon.backup.run"]
        letzte_sicherung = plan.last_run_id
        plan.action_verify_now()
        vrun = self.warte(Run.search([("plan_id", "=", plan.id), ("kind", "=", "pruefung")], limit=1))
        self.assertEqual((vrun.state, vrun.kind), ("fertig", "pruefung"), vrun.log)
        self.assertEqual(plan.last_run_id, letzte_sicherung)
        plan.write({"retention": True, "keep_last": 1, "keep_daily": 0, "keep_weekly": 0, "keep_monthly": 0})
        self.env["biricon.backup.run"]._cron_cleanup()
        prun = self.warte(Run.search([("plan_id", "=", plan.id), ("kind", "=", "prune")], limit=1))
        self.assertEqual((prun.state, prun.kind), ("fertig", "prune"), prun.log)
        repo.action_refresh_snapshots()
        self.assertEqual(len(repo.snapshot_ids.filtered(lambda s: s.state == "aktiv")), 1)

    def test_02_tick_startet_und_kehrt_sofort_zurueck(self):
        repo, plan = self.einrichten()
        Plan = self.env["biricon.backup.plan"]
        plan.write({"next_run": fields.Datetime.now() - timedelta(minutes=1), "with_filestore": False,
                    "with_config": False})
        zeiten = []
        t = time.monotonic()
        Plan._cron_tick()
        zeiten.append(time.monotonic() - t)
        run = plan.last_run_id
        self.assertEqual((run.state, run.kind), ("laeuft", "voll"))
        self.assertGreater(plan.next_run, fields.Datetime.now())
        self.assertEqual(plan.run_counter, 1)
        for _i in range(5):                                 # ticks while it runs: read only, start nothing
            t = time.monotonic()
            Plan._cron_tick()
            zeiten.append(time.monotonic() - t)
            time.sleep(0.5)
        self.assertEqual(self.env["biricon.backup.run"].search_count([("plan_id", "=", plan.id)]), 1)
        self.warte(run)
        t = time.monotonic()
        Plan._cron_tick()
        self.env["biricon.backup.run"]._cron_report()
        Plan._cron_overdue()
        self.env["biricon.backup.cloud.account"]._cron_cloud_sync()
        zeiten.append(time.monotonic() - t)
        self.assertEqual(run.state, "fertig", run.log)
        self.assertLess(max(zeiten), 5.0)                   # A3
        self.assertLess(sum(zeiten) / len(zeiten), 1.0)
        print("\n    A3: cron calls max %.2f s, mean %.2f s" % (max(zeiten), sum(zeiten) / len(zeiten)))
        # outside the window, suspended or archived: nothing starts
        plan.write({"next_run": fields.Datetime.now() - timedelta(minutes=1)})
        plan.action_suspend()
        Plan._cron_tick()
        self.assertEqual(plan.last_run_id, run)
        plan.action_resume()
        h = fields.Datetime.now().hour
        plan.write({"window_start": (h + 2) % 24, "window_end": (h + 3) % 24})
        Plan._cron_tick()
        self.assertEqual(plan.last_run_id, run)
        self.assertTrue(plan._im_fenster(fields.Datetime.now().replace(hour=(h + 2) % 24, minute=30)))
        # the second scheduled run is a difference run; every n-th is full
        plan.write({"window_start": 0, "window_end": 24})
        Plan._cron_tick()
        run2 = plan.last_run_id
        self.assertEqual(run2.kind, "differenz")
        run2.action_abort()                                 # the stop button asks the process to end
        self.warte(run2)
        self.assertIn(run2.state, ("abgebrochen", "fertig"))
        if run2.state == "abgebrochen":
            self.assertEqual(run2.error_code, "abgebrochen_benutzer")

    def test_03_abbruch_wiederholung_und_tote_prozesse(self):
        repo, plan = self.einrichten()
        Run = self.env["biricon.backup.run"]
        plan.notify_user_ids = [(4, self.verantwortlich.id)]
        # a run that gave way to DDL is repeated after 15 minutes, at most 4 times
        for n in range(1, 6):
            run = Run.create({"plan_id": plan.id, "repository_id": repo.id, "kind": "differenz",
                              "state": "laeuft", "started": fields.Datetime.now()})
            plan.next_run = fields.Datetime.now() + timedelta(days=1)
            run._abschliessen({"status": "abgebrochen", "code": "ddl_wartet", "log": ["x"],
                               "bericht": {"db": {"pg_dump_exit": 1}}})
            self.assertEqual((run.state, run.error_code), ("abgebrochen", "ddl_wartet"))
            self.assertTrue(run.error_text)
            if n <= 4:
                self.assertEqual(plan.retry_count, n)
                self.assertLess(plan.next_run, fields.Datetime.now() + timedelta(minutes=16))
                self.assertFalse(plan.activity_ids)
            else:
                self.assertEqual(plan.retry_count, 0)
                self.assertGreater(plan.next_run, fields.Datetime.now() + timedelta(hours=20))
                self.assertEqual(len(plan.activity_ids), 1)     # now people are told (internally)
        # a process that died without a result is noticed
        run = Run.create({"plan_id": plan.id, "repository_id": repo.id, "kind": "voll", "state": "laeuft",
                          "started": fields.Datetime.now() - timedelta(hours=1), "pid": 999999999})
        Run._status_einlesen()
        self.assertEqual((run.state, run.error_code), ("fehler", "prozess_gestorben"))
        self.assertEqual(plan.health, "fehler")
        self.assertEqual(len(plan.activity_ids), 1)             # no duplicate activity
        # a failed verification forces a full run (re-uploads missing chunks)
        run = Run.create({"plan_id": plan.id, "repository_id": repo.id, "kind": "pruefung", "state": "laeuft",
                          "started": fields.Datetime.now()})
        run._abschliessen({"status": "fehler", "code": "pruefung_fehlgeschlagen", "log": []})
        self.assertTrue(plan.force_full)
        # server asked for chunks we no longer have: next run full
        plan.force_full = False
        run = Run.create({"plan_id": plan.id, "repository_id": repo.id, "kind": "differenz", "state": "laeuft",
                          "started": fields.Datetime.now()})
        run._abschliessen({"status": "fehler", "code": "intern", "naechster_voll": True, "log": []})
        self.assertTrue(plan.force_full)
        # nothing of all that went to anybody but the chosen internal user
        self.nur_intern(plan)

    def test_04_ueberfaellig(self):
        repo, plan = self.einrichten()
        plan.notify_user_ids = [(4, self.verantwortlich.id)]
        Plan = self.env["biricon.backup.plan"]
        Plan._cron_overdue()
        self.assertFalse(plan.overdue)
        plan.last_ok = fields.Datetime.now() - timedelta(hours=30)
        Plan._cron_overdue()
        Plan._cron_overdue()
        self.assertTrue(plan.overdue)
        self.assertEqual(plan.health, "ueberfaellig")
        self.assertEqual(len(plan.activity_ids), 1)
        self.nur_intern(plan)
        plan.last_ok = fields.Datetime.now()
        Plan._cron_overdue()
        self.assertFalse(plan.overdue)

    def test_05_schutz(self):
        repo, plan = self.einrichten()
        # a neutralised copy never writes into the repository of the original
        self.env["ir.config_parameter"].sudo().set_param("biricon_backup.neutralisiert", "1")
        with self.assertRaises(UserError):
            plan.action_run_now()
        with self.assertRaises(UserError):
            self.env["biricon.backup.cloud.account"]._konto()._client()
        self.env["ir.config_parameter"].sudo().set_param("biricon_backup.neutralisiert", "0")
        # targets inside the data directory or an addons path are refused
        Ziel = self.env["biricon.backup.destination"]
        with self.assertRaises(UserError):
            Ziel.create({"name": "x", "type": "lokal", "path": os.path.join(tools.config["data_dir"], "bk")})
        with self.assertRaises(UserError):
            Ziel.create({"name": "x", "type": "lokal", "path": os.path.join(common.MODUL_PFAD, "bk")})
        with self.assertRaises(UserError):
            Ziel.create({"name": "x", "type": "lokal", "path": "relative"})
        # same disk only on purpose - wherever the temporary folder of this test run lives
        geraet = os.stat(tools.config["data_dir"]).st_dev
        neben = os.path.join(os.path.dirname(os.path.abspath(tools.config["data_dir"]).rstrip(os.sep)),
                             "bb-same-disk-%s" % os.urandom(3).hex())
        gleich = [p for p in (os.path.join(self.tmp, "same"), neben)
                  if os.stat(os.path.dirname(p)).st_dev == geraet]
        self.assertTrue(gleich, "no folder on the disk of the data directory to test with")
        with self.assertRaises(UserError):
            Ziel.create({"name": "x", "type": "lokal", "path": gleich[0]})
        self.assertFalse(os.path.exists(neben))
        Ziel.create({"name": "y", "type": "lokal", "path": gleich[0], "allow_same_disk": True})
        # secrets of targets: encrypted at rest, never readable again
        z = Ziel.create({"name": "s", "type": "sftp", "host": "sftp.example.invalid", "user": "u",
                         "path": "/backup", "host_key": "SHA256:abc", "secret": "top-secret"})
        z.invalidate_recordset()
        self.assertFalse(z.secret)
        self.assertTrue(z.secret_set)
        self.assertNotIn("top-secret", z.secret_enc)
        self.assertEqual(z._geheimnis(), "top-secret")
        self.assertNotIn("top-secret", json.dumps(z._beschreibung()))
        if not z.sftp_available:
            z.action_check()                    # paramiko missing: clean message, no crash
            self.assertEqual(z.state, "fehler")
            self.assertIn("paramiko", z.last_error)
        # the module's own neutralize.sql runs and does what it says
        konto = self.env["biricon.backup.cloud.account"]._konto()
        konto.write({"state": "aktiv", "instance_uid": P.neue_uuid()})
        self.env.flush_all()
        with file_open("biricon_backup/data/neutralize.sql") as f:
            self.env.cr.execute(f.read())
        self.env.invalidate_all()
        self.assertFalse(plan.active)
        self.assertEqual((konto.state, konto.instance_uid), ("neu", False))
        self.assertFalse(z.secret_enc)
        self.assertEqual(self.env["ir.config_parameter"].sudo().get_param("biricon_backup.neutralisiert"), "1")

    def test_06_rechte(self):
        repo, plan = self.einrichten()
        nutzer = new_test_user(self.env, "bb_user", groups="biricon_backup.group_backup_user")
        verwalter = new_test_user(self.env, "bb_manager", groups="biricon_backup.group_backup_manager")
        fremd = new_test_user(self.env, "bb_none", groups="base.group_user")
        self.assertEqual(plan.with_user(nutzer).name, plan.name)                 # may see the status
        with self.assertRaises(AccessError):
            plan.with_user(nutzer).write({"name": "x"})
        with self.assertRaises(AccessError):
            plan.with_user(fremd).read(["name"])
        plan.with_user(verwalter).write({"name": "by manager"})                 # may manage plans
        with self.assertRaises(AccessError):                                    # but no secrets ...
            repo.destination_id.with_user(verwalter).read(["secret_enc"])
        with self.assertRaises(AccessError):                                    # ... no new repository ...
            self.env["biricon.backup.setup.wizard"].with_user(verwalter).create(
                {"destination_id": repo.destination_id.id, "name": "x"})
        with self.assertRaises(AccessError):                                    # ... and no restore
            self.env["biricon.backup.restore.wizard"].with_user(verwalter).create({"repository_id": repo.id})
        with self.assertRaises(AccessError):
            self.env["biricon.backup.cloud.wizard"].with_user(verwalter).create({})
        with self.assertRaises(AccessError):
            repo.with_user(verwalter).unlink()

    def test_07_systemd_variante(self):
        """With 'auto' the run goes into its own systemd scope when that is possible."""
        self.env["ir.config_parameter"].sudo().set_param("biricon_backup.systemd_run", "auto")
        common._systemd.clear()
        repo, plan = self.einrichten()
        plan.write({"with_db": False, "with_filestore": False, "with_config": False})
        plan.action_run_now()
        run = self.warte(plan.last_run_id)
        self.assertEqual(run.state, "fertig", run.log)
        self.assertIn(run.variant, ("systemd", "popen"))
        print("\n    start variant with systemd_run=auto: %s" % run.variant)


@tagged("post_install", "-at_install", "biricon_backup")
class TestCloud(BackupFall):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = FakeCloud().start()
        cls.addClassCleanup(cls.srv.stop)

    def test_cloud_assistent_bestellung_sicherung_bericht(self):
        konto = self.env["biricon.backup.cloud.account"]._konto()
        self.assertEqual(konto.server_url, "https://www.biricon.eu")        # only the default value
        with self.assertRaises(UserError):
            konto.server_url = "http://backup.example.com"                   # https only
        konto.server_url = self.srv.url
        w = self.env["biricon.backup.cloud.wizard"].create({})
        self.assertEqual(w.state, "neu")
        w.action_register()
        self.assertEqual((konto.state, konto.server_id), ("unbestaetigt", "bbs-test-0001"))
        self.assertRegex(konto.pairing_code, r"^[A-Z2-9]{8}$")
        self.assertTrue(konto.instance_uid and konto.key_id)
        alt = konto.pairing_code
        w.action_new_pairing()
        self.assertNotEqual(konto.pairing_code, alt)
        self.assertEqual(w.action_open_pairing()["url"], konto.pairing_url)
        # the instance key is a file outside the database
        self.assertTrue(os.path.isfile(common.instanz_datei(self.env)))
        self.assertEqual(oct(os.stat(common.instanz_datei(self.env)).st_mode & 0o777), "0o600")
        # catalogue: everything comes from the server
        w.action_load_catalogue()
        self.assertEqual(w.package_ids.mapped("code"), ["test-10", "test-klein", "test-plus"])
        p = w.package_ids[0]
        self.assertEqual((p.price, p.months, p.monitoring), ("10.00 EUR", 12, True))
        self.assertTrue(w.terms_version)
        with self.assertRaises(UserError):
            w.action_order()                                                # no package chosen
        w.package_id = w.package_ids.filtered(lambda x: x.code == "test-plus")
        w.write({"accept_terms": True, "b_street": "Street 1", "b_zip": "1010", "b_city": "Vienna",
                 "b_country": "AT", "b_email": "billing@example.com", "b_vat": False})
        with self.assertRaises(UserError):
            w.action_order()                                                # needs a linked customer
        w.package_id = p
        w.accept_terms = False
        with self.assertRaises(UserError):
            w.action_order()
        w.accept_terms = True
        w.action_order()
        self.assertTrue(konto.order_ref and konto.order_number)
        self.assertEqual(konto.order_state, "offen")
        self.assertTrue(konto.payment_url.startswith("https://"))
        self.assertEqual(w.action_open_payment()["url"], konto.payment_url)
        bestellung = konto.order_ref
        w.action_order()                                                    # double click: same order
        self.assertEqual(konto.order_ref, bestellung)
        self.assertEqual(len(self.srv.bestellungen), 1)
        self.assertFalse(self.srv.bestellungen[bestellung]["rechnung"].get("uid"))
        # no repository before the payment arrived
        ziel = self.env["biricon.backup.destination"].create({"name": "cloud", "type": "cloud"})
        ziel.action_check()
        self.assertEqual(ziel.state, "ok")
        sw = self.env["biricon.backup.setup.wizard"].create({"destination_id": ziel.id, "name": "c"})
        with self.assertRaises(UserError):
            sw.action_create()
        self.assertFalse(os.path.exists(common.repo_datei(self.env, "x")))
        # payment arrives (set directly on the stand-in), the module sees the activation
        self.srv.freischalten(bestellung)
        w.action_sync()
        self.assertEqual((konto.state, konto.subscription_state, konto.package_code),
                         ("aktiv", "aktiv", "test-10"))
        self.assertFalse(konto.order_ref)
        self.assertEqual(konto.order_state, "freigeschaltet")
        self.assertTrue(konto.monitoring)
        self.assertEqual(konto.quota_bytes, 10 * 1024 ** 3)
        # repository in the cloud, backup, receipt, report
        repo, plan = self.einrichten(ziel)
        self.assertEqual(plan.destination_type, "cloud")
        self.assertIn(repo.repo_uid, self.srv.repos)
        self.assertEqual(sorted(self.srv.repos[repo.repo_uid]["objekte"]), ["config", "keys/wiederherstellung"])
        plan.write({"with_filestore": False, "with_config": False})
        plan.action_run_now()
        run = plan.last_run_id
        self.assertEqual(run.report_state, "offen")
        self.warte(run)
        self.assertEqual((run.state, run.error_code), ("fertig", False), run.log)
        self.assertEqual((run.report_state, run.server_rating), ("gesendet", "ok"))
        self.assertEqual(plan.server_rating, "ok")
        quittung = json.loads(run.snapshot_id.receipt)
        self.assertTrue(P.quittung_pruefen(
            [{"key_id": P.key_id(self.srv.pub), "alg": "ed25519", "pub": P.b64u(self.srv.pub)}], quittung))
        bericht = json.loads(self.srv.berichte[run.lauf_uid][0])
        self.assertEqual((bericht["ziel_art"], bericht["repo_id"], bericht["plan_id"], bericht["status"]),
                         ("cloud", repo.repo_uid, plan.plan_uid, "ok"))
        self.assertEqual(bericht["plan"]["intervall_stunden"], 24)
        text = json.dumps(bericht)
        self.assertNotIn(self.env.cr.dbname, text)          # numbers, codes and times only
        self.assertNotIn(tools.config["data_dir"], text)
        # the server never saw plain text: no chunk contains a well known string of the dump
        for blob in self.srv.repos[repo.repo_uid]["chunks"].values():
            self.assertNotIn(b"ir_module_module", blob)
        konto.action_sync()
        self.assertGreater(konto.used_bytes, 0)
        self.assertTrue(konto.usage_display)
        # the snapshot list comes back through the data plane
        uid = run.snapshot_id.snapshot_uid
        repo.snapshot_ids.unlink()
        repo.action_refresh_snapshots()
        self.assertEqual(repo.snapshot_ids.mapped("snapshot_uid"), [uid])
        # report repetition: server away at the end of the run -> pending -> sent by the cron
        self.srv.stop()
        self.env["ir.config_parameter"].sudo().set_param("biricon_backup.versuche", "2")   # keep the test short
        plan.action_run_now()
        run2 = plan.last_run_id
        self.warte(run2, 300)
        self.assertEqual(run2.state, "fehler")              # the cloud target itself was not reachable
        self.assertEqual(run2.error_code, "ziel_nicht_erreichbar")
        self.assertEqual(run2.report_state, "offen")
        self.assertEqual(run2.report_tries, 1)
        self.srv.start(self.srv.port)                      # same state, fresh listener
        run2.report_next = fields.Datetime.now() - timedelta(seconds=1)
        t = time.monotonic()
        self.env["biricon.backup.run"]._cron_report()       # only starts 'bbackup report'
        self.assertLess(time.monotonic() - t, 2.0)
        self.assertEqual(run2.report_tries, 2)
        ende = time.monotonic() + 60
        while time.monotonic() < ende and not (L.json_lesen(run2._dateien()["ergebnis"]) or {}).get("bericht_gesendet"):
            time.sleep(0.3)
        run2.report_next = fields.Datetime.now() - timedelta(seconds=1)
        self.env["biricon.backup.run"]._cron_report()
        self.assertEqual(run2.report_state, "gesendet")
        self.assertEqual(plan.server_rating, "fehlgeschlagen")
        self.assertIn("lauf_fehlgeschlagen", plan.server_findings)
        # a server with another identity: stop and warn, send nothing
        self.srv.server_id = "bbs-other-0002"
        with self.assertRaises(UserError):
            konto.action_sync()
        self.srv.server_id = "bbs-test-0001"
        self.env["biricon.backup.cloud.account"]._cron_cloud_sync()
        self.assertFalse(konto.last_error)
        # a run changes the same rows meanwhile: the hourly status gives way and does not fail
        with patch.object(type(konto), "_uebernehmen", side_effect=psycopg2.errors.SerializationFailure()):
            self.assertTrue(self.env["biricon.backup.cloud.account"]._cron_cloud_sync())
        self.assertFalse(konto.last_error)
        # the tests cannot be read: the error is noted and the status taken over before it stays
        konto.package_code = False
        with patch.object(type(konto), "_tests_abrufen", side_effect=P.BackupFehler("unreachable")):
            self.env["biricon.backup.cloud.account"]._cron_cloud_sync()
        self.assertTrue(konto.last_error)
        self.assertTrue(konto.package_code)


@tagged("post_install", "-at_install", "biricon_backup")
class TestHttp(HttpCase):

    def test_notfallpaket_und_fortschritt(self):
        tmp = tempfile.mkdtemp(prefix="bbodoo-", dir=os.environ.get("BBTEST_TMP"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.addCleanup(shutil.rmtree, common.zustand_dir(self.env), True)
        ziel = self.env["biricon.backup.destination"].create({
            "name": "h", "type": "lokal", "path": os.path.join(tmp, "r"), "allow_same_disk": True})
        w = self.env["biricon.backup.setup.wizard"].create({"destination_id": ziel.id, "name": "h"})
        w.action_create()
        repo = w.repository_id
        run = self.env["biricon.backup.run"].create({"repository_id": repo.id, "kind": "voll", "state": "laeuft",
                                                     "started": fields.Datetime.now()})
        L.json_schreiben(run._dateien()["status"], {"phase": "datenbank", "fortschritt": 50, "bytes_done": 7,
                                                    "bytes_total": 14, "heartbeat": int(time.time())})
        new_test_user(self.env, "bb_http_user", groups="biricon_backup.group_backup_user")
        new_test_user(self.env, "bb_http_none", groups="base.group_user")
        with mute_logger("odoo.http"):
            r = self.url_open("/biricon_backup/ui/notfallpaket/%d" % repo.id, allow_redirects=False)
            self.assertNotEqual(r.status_code, 200)         # not logged in: no download
            self.authenticate("bb_http_user", "bb_http_user")
            r = self.url_open("/biricon_backup/ui/notfallpaket/%d" % repo.id)
            self.assertEqual(r.status_code, 403)            # administrators only, with or without website
            self.assertEqual(self.url_open("/biricon_backup/ui/restore_script").status_code, 403)
        fortschritt = self.make_jsonrpc_request("/biricon_backup/ui/fortschritt/%d" % run.id, {})
        self.assertEqual((fortschritt["phase"], fortschritt["progress"], fortschritt["bytes_done"]),
                         ("datenbank", 50, 7))
        self.authenticate("admin", "admin")
        r = self.url_open("/biricon_backup/ui/notfallpaket/%d" % repo.id)
        self.assertEqual(r.status_code, 200)
        z = zipfile.ZipFile(io.BytesIO(r.content))
        self.assertEqual(sorted(z.namelist()), ["README.txt", "bbackup.pyz", "config.json", "restore_server.sh"])
        self.assertEqual(z.getinfo("restore_server.sh").external_attr >> 16 & 0o777, 0o755)
        self.assertTrue(z.read("restore_server.sh").startswith(b"#!/usr/bin/env bash"))
        self.assertIn("restore_server.sh", z.read("README.txt").decode())
        r = self.url_open("/biricon_backup/ui/restore_script")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, z.read("restore_server.sh"))
        self.assertNotIn(tools.config["data_dir"].encode(), r.content)      # nothing about this server
        konf = json.loads(z.read("config.json"))
        self.assertEqual(konf["repo_id"], repo.repo_uid)
        with open(common.repo_datei(self.env, repo.repo_uid), "rb") as f:
            mk = f.read().strip()
        for name in z.namelist():                           # never keys
            self.assertNotIn(mk, z.read(name))
        # the tool from the kit starts on its own
        pyz = os.path.join(tmp, "bbackup.pyz")
        with open(pyz, "wb") as f:
            f.write(z.read("bbackup.pyz"))
        import sys
        aus = subprocess.run([sys.executable, pyz, "--help"], capture_output=True, text=True, cwd=tmp, timeout=60)
        self.assertEqual(aus.returncode, 0, aus.stderr)
        self.assertIn("restore", aus.stdout)


@tagged("post_install", "-at_install", "biricon_backup")
class TestUebersetzung(TransactionCase):

    def test_pot_und_de_vollstaendig(self):
        """Every term of the template is in de.po and translated (and nothing else)."""
        import polib
        pot = polib.pofile(tools.misc.file_path("biricon_backup/i18n/biricon_backup.pot"))
        de = polib.pofile(tools.misc.file_path("biricon_backup/i18n/de.po"))
        self.assertGreater(len(pot), 300)
        self.assertEqual({e.msgid for e in pot}, {e.msgid for e in de})
        self.assertEqual([e.msgid for e in de if not e.msgstr], [])
        self.assertEqual([e.msgid for e in pot if e.msgstr], [])
        # placeholders survive the translation
        import re
        for e in de:
            self.assertEqual(sorted(re.findall(r"%\([a-z_]+\)s|%s", e.msgid)),
                             sorted(re.findall(r"%\([a-z_]+\)s|%s", e.msgstr)), e.msgid)
        # and the terms really arrive: field label, selection value, message from the code
        self.env["res.lang"]._activate_lang("de_DE")
        self.env["ir.module.module"]._load_module_terms(["biricon_backup"], ["de_DE"])
        Plan = self.env["biricon.backup.plan"].with_context(lang="de_DE")
        felder = Plan.fields_get(["force_full", "interval_type"])
        self.assertEqual(felder["force_full"]["string"], "Nächster Lauf voll")
        self.assertIn(("weeks", "Wochen"), [tuple(x) for x in felder["interval_type"]["selection"]])
        self.assertEqual(self.env(context={"lang": "de_DE"})._("The repository is not ready."),
                         "Das Repository ist nicht bereit.")
