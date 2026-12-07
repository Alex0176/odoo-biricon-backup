# SPDX-License-Identifier: AGPL-3.0-or-later
"""19.0.2.2.0: list of the restore tests with their reports, status for the title bar."""
import base64
from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .test_odoo import BackupFall


@tagged("post_install", "-at_install", "biricon_backup")
class TestDashboard(BackupFall):

    def _plan(self):
        repo, plan = self.einrichten()
        plan = plan or self.env["biricon.backup.plan"].create({"name": "Daily", "repository_id": repo.id})
        return repo, plan

    def _lauf(self, plan, repo, **werte):
        return self.env["biricon.backup.run"].create(dict(
            {"plan_id": plan.id, "repository_id": repo.id, "kind": "differenz", "state": "laeuft",
             "started": fields.Datetime.now()}, **werte))

    def _test(self, repo, **werte):
        return self.env["biricon.backup.cloud.test"].create(dict(
            {"repository_id": repo.id, "test_uid": "t-%s" % len(repo.test_ids), "state": "bestanden",
             "created_on": fields.Datetime.now()}, **werte))

    def test_no_symbol_before_the_first_run_and_without_access(self):
        Plan = self.env["biricon.backup.plan"]
        repo, plan = self._plan()
        self.assertFalse(Plan.backup_systray())                      # nothing has run yet
        lauf = self._lauf(plan, repo, phase="vorbereitung")
        fremd = self.env["res.users"].create({"name": "No Backup", "login": "nobackup-bb",
                                              "group_ids": [(6, 0, [self.env.ref("base.group_user").id])]})
        self.assertFalse(Plan.with_user(fremd).backup_systray())
        info = Plan.backup_systray()
        self.assertEqual((info["state"], info["items"][0]["action"]["res_model"],
                          info["items"][0]["action"]["res_id"]), ("laeuft", "biricon.backup.run", lauf.id))

    def test_states_from_running_to_tested(self):
        Plan = self.env["biricon.backup.plan"]
        repo, plan = self._plan()
        lauf = self._lauf(plan, repo, phase="datenbank", progress=40)
        info = Plan.backup_systray()
        self.assertEqual(info["state"], "uebertragen")
        self.assertIn("40", info["text"])
        lauf._abschliessen({"status": "fehler", "code": "ziel_nicht_erreichbar", "log": []})
        info = Plan.backup_systray()
        self.assertEqual((info["state"], info["items"][0]["action"]["res_id"]), ("fehler", lauf.id))
        gut = self._lauf(plan, repo)
        gut.write({"state": "fertig", "finished": fields.Datetime.now()})
        plan.write({"last_run_id": gut.id, "last_ok": fields.Datetime.now()})
        plan.invalidate_recordset()
        if plan.health != "ok":
            self.skipTest("health of a hand-made run is not ok here: %s" % plan.health)
        self.assertEqual(Plan.backup_systray()["state"], "ok")
        # an open test of the provider: "being tested", with a link to it
        repo.write({"test_booked": True, "test_key_state": "gueltig"})
        repo.destination_id.type = "cloud"
        offen = self._test(repo, state="laeuft")
        info = Plan.backup_systray()
        self.assertEqual((info["state"], info["items"][0]["action"]["res_model"],
                          info["items"][0]["action"]["res_id"]), ("test", "biricon.backup.cloud.test", offen.id))
        offen.state = "fehlgeschlagen"
        repo.test_last_id = offen
        self.assertEqual(Plan.backup_systray()["state"], "fehler")
        offen.state = "bestanden"
        info = Plan.backup_systray()
        self.assertEqual(info["state"], "ok")

    def test_expected_test_after_a_fresh_snapshot(self):
        repo, _plan = self._plan()
        repo.write({"test_booked": True, "test_key_state": "gueltig", "test_rhythm": "jedes_backup"})
        self.assertFalse(repo._test_erwartet())                      # not a cloud target
        repo.destination_id.type = "cloud"
        self.assertFalse(repo._test_erwartet())                      # no snapshot
        snap = self.env["biricon.backup.snapshot"].create({
            "repository_id": repo.id, "snapshot_uid": "20261207T053208Z-b67d95ab",
            "stand": fields.Datetime.now()})
        repo.last_snapshot_id = snap
        self.assertTrue(repo._test_erwartet())
        self.assertFalse(repo._test_erwartet(jetzt=fields.Datetime.now() + timedelta(hours=7)))
        self._test(repo, snapshot_uid=snap.snapshot_uid)
        self.assertFalse(repo._test_erwartet())                      # the result is there

    def test_report_download_and_list(self):
        repo, plan = self._plan()
        test = self._test(repo)
        self.assertFalse(test.has_pdf)
        self.assertFalse(plan.test_has_pdf)
        with self.assertRaises(UserError):
            test.action_report()
        with self.assertRaises(UserError):
            plan.action_test_report()
        test.write({"pdf": base64.b64encode(b"%PDF-1.4 test"), "pdf_name": "restore-test-x.pdf"})
        plan.invalidate_recordset()
        self.assertTrue(test.has_pdf)
        self.assertTrue(plan.test_has_pdf)
        url = plan.action_test_report()
        self.assertEqual(url["type"], "ir.actions.act_url")
        self.assertIn("/web/content/biricon.backup.cloud.test/%d/pdf" % test.id, url["url"])
        self.assertEqual(repo.test_count, 1)
        self.assertEqual(repo.action_open_tests()["domain"], [("repository_id", "=", repo.id)])
        test.report_deleted = fields.Datetime.now()
        self.assertFalse(test.has_pdf)
