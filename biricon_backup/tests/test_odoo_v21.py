# SPDX-License-Identifier: AGPL-3.0-or-later
"""19.0.2.1.0: findings of the field test (schedule after a manual run, real
end of a run, status read on demand), all addons paths, environment manifest
written by a real run, next step in the cloud message."""
import os
import time
from datetime import timedelta

from odoo import fields, tools
from odoo.exceptions import UserError
from odoo.tests import tagged

from ..lib import bb_lauf as L
from ..models import common
from .test_odoo import BackupFall


@tagged("post_install", "-at_install", "biricon_backup")
class TestPraxisbefunde(BackupFall):

    def schnell(self, plan):
        plan.write({"with_filestore": False, "with_config": False, "with_addons": False,
                    "verify_policy": "vorhanden"})

    def prozess_ende(self, run, sekunden=240):
        """Wait until the process is gone - WITHOUT letting Odoo read the result."""
        ende = time.monotonic() + sekunden
        while time.monotonic() < ende:
            if L.json_lesen(run._dateien()["ergebnis"]) and not L.pid_lebt(run.pid):
                return L.json_lesen(run._dateien()["ergebnis"])
            time.sleep(0.2)
        self.fail("run did not finish")

    def test_01_h1_kein_zweiter_lauf_nach_handstart(self):
        """H1: the first run of a new plan was started by hand. The scheduler
        must not start another full run right behind it."""
        repo, plan = self.einrichten()
        self.schnell(plan)
        Plan, Run = self.env["biricon.backup.plan"], self.env["biricon.backup.run"]
        self.assertLessEqual(plan.next_run, fields.Datetime.now(), "a new plan is due at once")
        plan.action_run_now()
        run = self.warte(plan.last_run_id)
        self.assertEqual((run.state, run.kind), ("fertig", "voll"), run.log)
        self.assertGreater(plan.next_run, fields.Datetime.now(), "the manual run was the run of this period")
        self.assertLessEqual(plan.next_run, fields.Datetime.now() + plan._intervall())
        Plan._cron_tick()
        self.assertEqual(Run.search([("plan_id", "=", plan.id)]), run, "the tick starts nothing")
        self.assertEqual(plan.run_counter, 1)
        # the next scheduled run is a difference run, not a second full one
        plan.next_run = fields.Datetime.now() - timedelta(seconds=1)
        Plan._cron_tick()
        zweiter = plan.last_run_id
        self.assertNotEqual(zweiter, run)
        self.assertEqual(zweiter.kind, "differenz")
        self.warte(zweiter)
        self.assertEqual(plan.run_counter, 2)
        # a date in the future is kept (the rhythm of the plan does not move)
        termin = fields.Datetime.now() + timedelta(hours=3)
        plan.next_run = termin
        plan.action_run_now()
        self.warte(plan.last_run_id)
        self.assertEqual(plan.next_run, termin)
        self.assertEqual(plan.run_counter, 3)
        # a failed manual run does not move the date: the scheduler repeats it
        plan.next_run = vorbei = fields.Datetime.now() - timedelta(minutes=1)
        fehl = Run.create({"plan_id": plan.id, "repository_id": repo.id, "kind": "differenz",
                           "state": "laeuft", "started": fields.Datetime.now()})
        fehl._abschliessen({"status": "fehler", "code": "ziel_nicht_erreichbar", "log": []})
        self.assertEqual(plan.next_run, vorbei)
        # a full run by hand starts the count of the full-run rhythm again
        plan.action_run_full()
        self.warte(plan.last_run_id)
        self.assertEqual((plan.last_run_id.kind, plan.run_counter), ("voll", 1))
        # very old date and a short interval: one step, no endless loop
        plan.write({"interval_type": "minutes", "interval_number": 5,
                    "next_run": fields.Datetime.now() - timedelta(days=4000)})
        t = time.monotonic()
        werte = plan._naechster_termin()
        self.assertLess(time.monotonic() - t, 2.0)
        self.assertGreater(werte["next_run"], fields.Datetime.now())

    def test_02_h2_echtes_ende_und_status_bei_bedarf(self):
        """H2 / finding 9: the run ends when the process ends, not when the
        5-minute cron notices; the next action reads the result itself."""
        repo, plan = self.einrichten()
        self.schnell(plan)
        plan.action_run_now()
        run = plan.last_run_id
        erg = self.prozess_ende(run)
        time.sleep(2.1)                                     # "the cron comes later"
        self.assertEqual(run.state, "laeuft")
        self.assertTrue(plan.running)
        # an action on the plan takes the finished run over instead of refusing
        plan.action_verify_now()
        self.assertEqual(run.state, "fertig", run.log)
        ende = fields.Datetime.to_datetime(erg["ende"].replace("T", " ").rstrip("Z"))
        self.assertEqual(run.finished, ende, "end of the process, not the time of reading")
        self.assertLess(run.finished, fields.Datetime.now() - timedelta(seconds=1))
        self.assertEqual(plan.last_ok, ende)
        self.assertIn("phase times:", run.log)
        self.assertEqual([p["phase"] for p in erg["phasen"]][0], "vorbereitung")
        self.assertIn("pruefung", [p["phase"] for p in erg["phasen"]])
        self.assertLess(sum(p["s"] for p in erg["phasen"]), 120)
        pruef = self.env["biricon.backup.run"].search([("plan_id", "=", plan.id), ("kind", "=", "pruefung")])
        self.assertEqual(len(pruef), 1)
        # the progress request of the user interface does the same
        self.prozess_ende(pruef)
        self.assertEqual(pruef.state, "laeuft")
        pruef._einlesen_wenn_fertig()
        self.assertEqual(pruef.state, "fertig", pruef.log)
        # a run that still works is left alone
        lebt = self.env["biricon.backup.run"].create({
            "plan_id": plan.id, "repository_id": repo.id, "kind": "differenz", "state": "laeuft",
            "started": fields.Datetime.now(), "pid": os.getpid()})
        self.assertEqual(lebt._einlesen_wenn_fertig(), lebt)
        with self.assertRaises(UserError):
            plan.action_run_now()
        self.assertEqual(lebt.state, "laeuft")
        # times of the result are taken as they are, nonsense is not
        jetzt = fields.Datetime.now()
        lebt.started = jetzt - timedelta(minutes=10)
        lebt._abschliessen({"status": "ok", "log": [], "ende": L.P.zeit_text(time.time() - 240)})
        self.assertAlmostEqual(lebt.duration_min, 6.0, delta=0.2)
        for unsinn in (L.P.zeit_text(time.time() + 3600), L.P.zeit_text(time.time() - 86400), "x", None):
            r = self.env["biricon.backup.run"].create({
                "plan_id": plan.id, "repository_id": repo.id, "kind": "pruefung", "state": "laeuft",
                "started": jetzt})
            r._abschliessen({"status": "ok", "log": [], "ende": unsinn})
            self.assertLessEqual(abs((r.finished - fields.Datetime.now()).total_seconds()), 5)

    def test_03_alle_addons_pfade_und_umgebungsmanifest(self):
        repo, plan = self.einrichten()
        alle = common.addons_vorschlag()
        kern = os.path.realpath(common.kern_pfad())
        self.assertFalse([p for p in alle if os.path.realpath(p).startswith(kern + os.sep)])
        # default of a new plan: every addons path of the configuration outside the core
        neu = self.env["biricon.backup.plan"].create({"name": "n", "repository_id": repo.id})
        self.assertTrue(neu.with_addons and neu.addons_auto)
        neu.addons_paths = "/somewhere/else"
        self.assertEqual(neu._addons_liste(), ["/somewhere/else"] + alle)
        neu.addons_paths = "\n".join(alle[:1])
        self.assertEqual(neu._addons_liste(), alle)                         # no duplicates
        neu.addons_auto = False
        self.assertEqual(neu._addons_liste(), alle[:1])
        neu.active = False
        # what Odoo tells the backup process about its environment
        u = common.umgebung_daten()
        self.assertEqual(u["kern_pfad"], common.kern_pfad())
        self.assertTrue(os.path.isfile(os.path.join(u["kern_pfad"], "odoo-bin")))
        self.assertEqual(u["addons_pfade"], list(tools.config["addons_path"]))
        self.assertEqual(u["data_dir"], tools.config["data_dir"])
        self.assertNotIn("passw", str(sorted(u)).lower())
        # a real run stores the environment manifest inside the encrypted snapshot
        plan.write({"with_filestore": False, "verify_policy": "vorhanden"})
        plan.action_run_now()
        run = self.warte(plan.last_run_id)
        self.assertEqual(run.state, "fertig", run.log)
        offen = repo._oeffnen()
        try:
            m = offen.manifest(run.snapshot_id.snapshot_uid)
        finally:
            offen.ziel.schliessen()
        um = m["umgebung"]
        self.assertEqual(um["kern"]["pfad"], common.kern_pfad())
        self.assertEqual(um["addons_pfade"], list(tools.config["addons_path"]))
        self.assertEqual(um["postgres"]["rolle"]["name"], self.env.cr.execute("SELECT current_user") or self.env.cr.fetchone()[0])
        self.assertTrue(um["python"]["version"] and um["os"].get("arch"))
        self.assertEqual([a["pfad"] for a in m["teile"]["addons"]], [common.MODUL_PFAD])
        self.assertIn("addons", um["unvollstaendig"], "paths of the configuration that are not backed up are named")
        self.assertTrue(um["addons_nicht_gesichert"])
        if um["kern"].get("git"):
            self.assertRegex(um["kern"]["commit"], r"^[0-9a-f]{40}$")
        # the report to a monitoring server carries nothing of it
        erg = L.json_lesen(run._dateien()["ergebnis"])
        self.assertNotIn("umgebung", erg["bericht"])
        self.assertNotIn(common.kern_pfad(), str(erg["bericht"]))

    def test_05_edition_und_kern_als_dateien(self):
        """Enterprise is recognised by web_enterprise in any addons path; then
        (and whenever the core cannot be fetched from the public repository)
        the core itself is a source of the backup. Stand-in only: this host
        has no Odoo Enterprise."""
        from unittest.mock import patch
        from odoo.tools import file_open
        repo, plan = self.einrichten()
        self.assertEqual(common.edition(self.env), "community")
        self.assertEqual((plan.edition, plan.core_files), ("community", "auto"))
        attrappe = os.path.join(self.tmp, "ent")
        os.makedirs(os.path.join(attrappe, "web_enterprise"))
        with open(os.path.join(attrappe, "web_enterprise", "__manifest__.py"), "w") as f:
            f.write("{'name': 'x'}\n")
        pfade = list(tools.config["addons_path"]) + [attrappe]
        with patch.object(common, "_addons_pfade", return_value=pfade):
            self.assertEqual(common.edition(self.env), "enterprise")
            plan.invalidate_recordset(["edition"])
            self.assertEqual(plan.edition, "enterprise")
            self.assertEqual(common.umgebung_daten(self.env)["edition"], "enterprise")
        plan.invalidate_recordset(["edition"])
        # the core is handed to the backup process as a source, without data directory and venv
        run = self.env["biricon.backup.run"].create({"plan_id": plan.id, "repository_id": repo.id,
                                                     "kind": "voll", "state": "wartend"})
        job = plan._job(run, "voll")
        kq = job["quellen"]["kern"]
        self.assertEqual((kq["pfad"], kq["modus"], kq["paket"]), (common.kern_pfad(), "auto", False))
        self.assertTrue(os.path.isfile(os.path.join(kq["pfad"], "odoo-bin")))
        self.assertIn(tools.config["data_dir"], kq["ausschluss"])
        self.assertEqual(job["umgebung"]["edition"], "community")
        plan.core_files = "immer"
        self.assertEqual(plan._job(run, "voll")["quellen"]["kern"]["modus"], "immer")
        plan.with_addons = False
        self.assertIsNone(plan._job(run, "voll")["quellen"]["kern"])
        run.unlink()
        # the neutralisation of this module takes the subscription code off a copy
        # and leaves the expiration date alone
        param = self.env["ir.config_parameter"].sudo()
        param.set_param("database.enterprise_code", "M123")
        param.set_param("database.expiration_date", "2030-01-01 00:00:00")
        self.env.flush_all()
        with file_open("biricon_backup/data/neutralize.sql") as f:
            self.env.cr.execute(f.read())
        self.env.invalidate_all()
        self.env.registry.clear_cache()
        self.assertFalse(param.get_param("database.enterprise_code"))
        self.assertEqual(param.get_param("database.expiration_date"), "2030-01-01 00:00:00")

    def test_04_cloud_repository_ohne_kopplung_nennt_den_naechsten_schritt(self):
        """H3/G1: creating a repository in the cloud before registering says what to do."""
        ziel = self.env["biricon.backup.destination"].create({"name": "cloud", "type": "cloud"})
        w = self.env["biricon.backup.setup.wizard"].create({"destination_id": ziel.id, "name": "c"})
        with self.assertRaises(UserError) as fehler:
            w.action_create()
        text = str(fehler.exception)
        self.assertIn("Biricon Cloud", text)
        self.assertIn("register", text)
        self.assertIn("Then create the repository", text)
        self.assertFalse(self.env["biricon.backup.repository"].search([("destination_id", "=", ziel.id)]))


@tagged("post_install", "-at_install", "biricon_backup")
class TestCloudAnlageWiederholbar(BackupFall):
    """Finding 13: the server creates the repository before the local
    transaction is committed. An abort afterwards must not leave an orphan
    that uses up the package."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from .fake_cloud import FakeCloud
        cls.srv = FakeCloud().start()
        cls.addClassCleanup(cls.srv.stop)

    def test_abbruch_nach_dem_serveraufruf(self):
        from unittest.mock import patch
        from ..lib import bb_repo as R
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
        Repo = self.env["biricon.backup.repository"]
        Assistent = self.env["biricon.backup.setup.wizard"]
        # 1st attempt: dies right after the server created the repository
        with patch.object(R.Repo, "anlegen", side_effect=RuntimeError("worker killed")), \
                self.assertRaises(RuntimeError), self.env.cr.savepoint():
            Assistent.create({"destination_id": ziel.id, "name": "c"}).action_create()
        self.assertEqual(len(self.srv.repos), 1, "the server has the repository")
        self.assertFalse(Repo.search([("destination_id", "=", ziel.id)]), "the database has not")
        waise = list(self.srv.repos)[0]
        # 2nd attempt: everything is written (config, key slot), then the transaction is rolled back
        with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint():
            sw = Assistent.create({"destination_id": ziel.id, "name": "c"})
            sw.action_create()
            self.assertEqual(sw.repository_id.repo_uid, waise)
            schluessel_2 = sw.recovery_key
            1 / 0
        self.assertEqual(list(self.srv.repos), [waise])
        self.assertTrue(self.srv.repos[waise]["objekte"], "the key slot is on the server")
        self.assertFalse(Repo.search([("destination_id", "=", ziel.id)]))
        # 3rd attempt succeeds with the same repository and the same keys - the package
        # (one repository) is not used up by orphans
        sw = Assistent.create({"destination_id": ziel.id, "name": "c"})
        sw.action_create()
        repo = sw.repository_id
        self.assertEqual((repo.repo_uid, repo.state), (waise, "bereit"))
        self.assertEqual(list(self.srv.repos), [waise])
        self.assertEqual(sw.recovery_key, schluessel_2, "the key that is on the server is the one shown")
        offen = repo._oeffnen()
        try:
            from ..lib import bb_crypto as C
            mk = offen.mk_aus_geheimnis(sw.recovery_key)
            self.assertEqual(C.Schluessel(mk, repo.repo_uid).fingerabdruck, repo.key_fingerprint)
        finally:
            offen.ziel.schliessen()
        sw.confirm_input = "-".join(sw.recovery_key.split("-")[-2:]).lower()
        sw.action_confirm()
        self.assertTrue(repo.recovery_confirmed)
        # a further repository is a new one, not the noted id again
        sw2 = Assistent.create({"destination_id": ziel.id, "name": "d"})
        sw2.action_create()
        self.assertNotEqual(sw2.repository_id.repo_uid, waise)
        self.assertEqual(len(self.srv.repos), 2)


@tagged("post_install", "-at_install", "biricon_backup")
class TestCloudWiederherstellungstest(BackupFall):
    """Extra of the Biricon Cloud (protocol E11): the option when ordering, the
    sealed key, the series of tests with reports. The tests themselves run at
    the provider - never in this module."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from .fake_cloud import ERWEITERUNGEN, FakeCloud
        cls.srv = FakeCloud(faehigkeiten=ERWEITERUNGEN + ["wiederherstellungstest"]).start()
        cls.addClassCleanup(cls.srv.stop)
        cls.alt = FakeCloud(faehigkeiten=ERWEITERUNGEN).start()
        cls.addClassCleanup(cls.alt.stop)

    def assistent(self, srv):
        konto = self.env["biricon.backup.cloud.account"]._konto()
        konto.server_url = srv.url
        w = self.env["biricon.backup.cloud.wizard"].create({})
        w.action_register()
        w.action_load_catalogue()
        w.package_id = w.package_ids[0]
        w.write({"accept_terms": True, "b_street": "Street 1", "b_zip": "1010", "b_city": "Vienna",
                 "b_country": "AT", "b_email": "billing@example.com"})
        return konto, w

    def test_01_server_ohne_die_faehigkeit(self):
        konto, w = self.assistent(self.alt)
        self.assertFalse(w.test_available)
        self.assertFalse(w.test_option_ids)
        w.test_wanted = True
        with self.assertRaises(UserError):
            w.action_order()
        w.test_wanted = False
        w.action_order()
        self.assertNotIn("wiederherstellungstest", str(self.alt.bestellungen))
        self.assertIsNone(list(self.alt.bestellungen.values())[0]["test"])

    def test_02_buchen_versiegeln_berichte(self):
        from ..lib import bb_proto as P
        konto, w = self.assistent(self.srv)
        Test = self.env["biricon.backup.cloud.test"]
        # 1 the option is offered by the server, nothing about it is built in
        self.assertTrue(w.test_available)
        self.assertEqual(w.package_ids.mapped("code"), ["test-10", "test-klein", "test-plus"])
        self.assertEqual(w.test_option_ids.mapped("code"), ["test-taeglich"])
        self.assertEqual((w.test_option_ids.price, w.test_option_ids.test_rhythm), ("5.00 EUR", "taeglich"))
        self.assertEqual((w.test_consent_text, w.test_consent_version),
                         ("Consent text of the provider.", "2026-12"))
        # no order without the explicit consent and without an option
        w.test_wanted = True
        with self.assertRaises(UserError):
            w.action_order()
        w.test_consent = True
        with self.assertRaises(UserError):
            w.action_order()
        w.test_option_id = w.test_option_ids
        w.action_order()
        bestellung = self.srv.bestellungen[konto.order_ref]
        self.assertEqual((bestellung["test"]["gewuenscht"], bestellung["test"]["option"],
                          bestellung["test"]["einwilligung_version"]), (True, "test-taeglich", "2026-12"))
        self.srv.freischalten(konto.order_ref)
        w.action_sync()
        self.assertEqual(konto.test_runner_key_id, P.key_id(self.srv.runner_pub()))
        ziel = self.env["biricon.backup.destination"].create({"name": "cloud", "type": "cloud"})
        sw = self.env["biricon.backup.setup.wizard"].create({"destination_id": ziel.id, "name": "c"})
        sw.action_create()
        schluessel = sw.recovery_key
        sw.confirm_input = "-".join(schluessel.split("-")[-2:]).lower()
        sw.action_confirm()
        repo = sw.repository_id
        plan = repo.plan_ids
        plan.notify_user_ids = [(6, 0, self.verantwortlich.ids)]
        konto.action_sync()
        self.assertEqual((repo.test_booked, repo.test_rhythm, repo.test_key_state), (True, "taeglich", "fehlt"))
        # 2 deposit: only with consent, only the key of this repository, only sealed
        Hinterlegen = self.env["biricon.backup.cloud.test.key.wizard"]
        with self.assertRaises(UserError):
            Hinterlegen.create({"repository_id": repo.id, "recovery_key": schluessel}).action_deposit()
        with self.assertRaises(UserError):
            Hinterlegen.create({"repository_id": repo.id, "recovery_key": "nonsense", "consent": True}).action_deposit()
        from ..lib import bb_crypto as C
        with self.assertRaises(UserError):
            Hinterlegen.create({"repository_id": repo.id, "recovery_key": C.wk_text(C.wk_neu()),
                                "consent": True}).action_deposit()
        self.assertFalse(self.srv.siegel_roh, "nothing was sent so far")
        hw = Hinterlegen.create({"repository_id": repo.id, "recovery_key": schluessel.lower(), "consent": True})
        hw.action_deposit()
        self.assertFalse(hw.recovery_key, "the key is not kept in the database")
        self.assertEqual(repo.test_key_state, "gueltig")
        self.assertTrue(repo.test_key_on)
        self.assertEqual(len(self.srv.siegel_roh), 1)
        for teil in schluessel.split("-"):
            self.assertNotIn(teil.encode(), self.srv.siegel_roh[0], "the plain key never leaves the instance")
        self.assertEqual(self.srv.siegel_oeffnen(repo.repo_uid), schluessel,
                         "only the test runner opens the seal, and it holds exactly the recovery key")
        # the key of the test environment changed: the module reads it again and seals again
        self.srv.runner_sk = bytes(range(0x30, 0x50))
        Hinterlegen.create({"repository_id": repo.id, "recovery_key": schluessel, "consent": True}).action_deposit()
        self.assertEqual(self.srv.siegel_oeffnen(repo.repo_uid), schluessel)
        self.assertEqual(konto.test_runner_key_id, P.key_id(self.srv.runner_pub()))
        # 3 the series of tests comes back with the sync
        snap = "20261206T100000Z-0a1b2c3d"
        t_gut = self.srv.test_anlegen(repo.repo_uid, snap)
        konto.action_sync()
        test = Test.search([("repository_id", "=", repo.id)])
        self.assertEqual(len(test), 1)
        self.assertEqual((test.test_uid, test.state, test.snapshot_uid), (t_gut["test_id"], "bestanden", snap))
        self.assertEqual((test.works_state, test.tested_state, test.current_state), ("ok", "ok", "gelb"))
        self.assertIn("40 h", test.current_text)
        self.assertEqual((test.restore_s, test.restore_display, test.duration_display),
                         (432, "7 min 12 s", "16 min 40 s"))
        self.assertTrue(test.test_start and test.test_end and test.test_start < test.test_end)
        self.assertEqual(test.proof_state, "gueltig")
        import base64
        self.assertEqual(base64.b64decode(test.pdf), b"%PDF-1.4 test report")
        self.assertIn("module", test.checks)
        self.assertEqual(repo.test_last_id, test)
        self.assertEqual((plan.test_booked, plan.test_tested_state, plan.test_restore_display),
                         (True, "ok", "7 min 12 s"))
        self.assertFalse(plan.activity_ids)
        # a failed test: internal alarm like a failed run; an unsigned or altered report is shown as such
        t_schlecht = self.srv.test_anlegen(repo.repo_uid, snap, status="fehlgeschlagen",
                                           grund="pruefung_fehlgeschlagen", signieren=False)
        self.srv.test_anlegen(repo.repo_uid, snap, status="ausgefallen", grund="schluessel_fehlt")
        t_falsch = self.srv.test_anlegen(repo.repo_uid, snap)
        self.srv.test_pdfs[t_falsch["test_id"]] = b"%PDF-1.4 another report"
        konto.action_sync()
        konto.action_sync()                                 # nothing twice
        tests = {t.test_uid: t for t in Test.search([("repository_id", "=", repo.id)])}
        self.assertEqual(len(tests), 4)
        self.assertEqual(tests[t_schlecht["test_id"]].proof_state, "ungueltig")
        self.assertEqual(tests[t_schlecht["test_id"]].tested_state, "rot")
        self.assertEqual(tests[t_falsch["test_id"]].proof_state, "pdf_abweichend")
        alarm = plan.activity_ids.filtered(lambda a: a.summary == "Restore test in the Biricon Cloud failed")
        self.assertEqual(len(alarm), 1)
        self.nur_intern(plan)
        self.assertEqual(repo.test_last_id.test_uid, t_falsch["test_id"], "the newest test with a result")
        # reports hold business data: users who only watch backups do not get them
        from odoo.exceptions import AccessError
        from odoo.tests import new_test_user
        nutzer = new_test_user(self.env, "bb_test_user", groups="biricon_backup.group_backup_user")
        self.assertEqual(repo.with_user(nutzer).test_tested_state, "ok")
        gesehen = Test.with_user(nutzer).search([("repository_id", "=", repo.id)])
        self.assertEqual(len(gesehen), 4)                   # the series, its statements and times ...
        self.assertEqual(gesehen[0].restore_display, "7 min 12 s")
        with self.assertRaises(AccessError):                # ... but not the reports
            gesehen.read(["pdf"])
        with self.assertRaises(AccessError):
            repo.with_user(nutzer).read(["test_pdf"])
        repo.with_user(nutzer).web_read({"name": {}, "test_last_id": {"fields": {"display_name": {}}},
                                         "test_works_state": {}, "test_start": {}})
        verwalter = new_test_user(self.env, "bb_test_manager", groups="biricon_backup.group_backup_manager")
        self.assertTrue(Test.with_user(verwalter).browse(test.id).pdf)
        # 4 revoke: the seal is gone on the server at once
        repo.action_test_key_revoke()
        self.assertNotIn(repo.repo_uid, self.srv.siegel)
        self.assertEqual(repo.test_key_state, "fehlt")
        # the hourly cron does the same as the button and never raises
        self.srv.test_anlegen(repo.repo_uid, "20261207T100000Z-0a1b2c3d")
        self.env["biricon.backup.cloud.account"]._cron_cloud_sync()
        self.assertEqual(Test.search_count([("repository_id", "=", repo.id)]), 5)
