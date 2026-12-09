# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dashboard, reports of the restore tests and the status symbol in the title bar."""
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

DATEN_PHASEN = ("filestore", "datenbank", "addons", "kern", "schnappschuss", "basis", "wal")
TEST_OFFEN = ("geplant", "laeuft")
TEST_ROT = ("fehlgeschlagen", "ausgefallen")
RANG = {"fehler": 5, "laeuft": 4, "uebertragen": 4, "test": 3, "warnung": 2, "ok": 1}


class BackupCloudTest(models.Model):
    _inherit = "biricon.backup.cloud.test"

    has_pdf = fields.Boolean(string="Report Available", compute="_compute_has_pdf")

    @api.depends("pdf_name", "report_deleted")
    def _compute_has_pdf(self):
        for r in self:
            r.has_pdf = bool(r.pdf_name and not r.report_deleted)   # the name is set with the file

    def action_report(self):
        """Download the signed report (screenshots with business data: managers only)."""
        self.ensure_one()
        if not self.env.user.has_group("biricon_backup.group_backup_manager"):
            raise UserError(_("The report contains screenshots with business data. Only backup "
                              "managers may open it."))
        if not self.has_pdf:
            raise UserError(_("There is no report for this test (yet)."))
        return {"type": "ir.actions.act_url", "target": "new",
                "url": "/web/content/biricon.backup.cloud.test/%d/pdf?download=true&filename=%s" % (
                    self.id, self.pdf_name or "report.pdf")}


class BackupRepository(models.Model):
    _inherit = "biricon.backup.repository"

    test_count = fields.Integer(string="Number of Restore Tests", compute="_compute_test_count")

    def _compute_test_count(self):
        daten = dict(self.env["biricon.backup.cloud.test"]._read_group(
            [("repository_id", "in", self.ids)], ["repository_id"], ["__count"]))
        for r in self:
            r.test_count = daten.get(r, 0)

    def action_open_tests(self):
        self.ensure_one()
        aktion = self.env["ir.actions.act_window"]._for_xml_id("biricon_backup.action_cloud_test")
        aktion["domain"] = [("repository_id", "=", self.id)]
        return aktion

    def action_test_report(self):
        self.ensure_one()
        test = self.env["biricon.backup.cloud.test"].search(
            [("repository_id", "=", self.id), ("pdf_name", "!=", False), ("report_deleted", "=", False)],
            limit=1)
        if not test:
            raise UserError(_("There is no report of a restore test for this repository yet."))
        return test.action_report()

    def _test_erwartet(self, jetzt=None):
        """True while the result of a restore test is still to come: a test of the provider is open,
        or the newest snapshot is fresh and the booked rhythm will test it."""
        self.ensure_one()
        if not self.test_booked or self.destination_id.type != "cloud" or self.test_key_state != "gueltig":
            return False
        jetzt = jetzt or fields.Datetime.now()
        Test = self.env["biricon.backup.cloud.test"].sudo()
        if Test.search_count([("repository_id", "=", self.id), ("state", "in", TEST_OFFEN),
                              ("created_on", ">", jetzt - timedelta(hours=12))], limit=1):
            return True
        snap = self.last_snapshot_id
        if not snap or not snap.stand:
            return False
        if Test.search_count([("repository_id", "=", self.id), ("snapshot_uid", "=", snap.snapshot_uid)],
                             limit=1):
            return False
        # after every backup: until the test shows up (at most 6 h); other rhythms: a short look
        frist = timedelta(hours=6) if self.test_rhythm == "jedes_backup" else timedelta(minutes=20)
        bezug = snap.create_date or snap.stand
        return bezug > jetzt - frist


class BackupPlan(models.Model):
    _inherit = "biricon.backup.plan"

    test_has_pdf = fields.Boolean(compute="_compute_test_has_pdf")

    def _compute_test_has_pdf(self):
        Test = self.env["biricon.backup.cloud.test"].sudo()
        for r in self:
            r.test_has_pdf = bool(r.repository_id and Test.search_count(
                [("repository_id", "=", r.repository_id.id), ("pdf_name", "!=", False),
                 ("report_deleted", "=", False)], limit=1))

    def action_open_tests(self):
        self.ensure_one()
        return self.repository_id.action_open_tests()

    def action_test_report(self):
        self.ensure_one()
        return self.repository_id.action_test_report()

    @api.model
    def _tests_nachlesen(self):
        """Between the hourly status calls: read the restore tests while a result is expected,
        so that the dashboard shows 'being tested' and the result soon after the backup."""
        if self.env["ir.config_parameter"].sudo().get_param("biricon_backup.neutralisiert") == "1":
            return False
        repos = self.env["biricon.backup.repository"].sudo().search([("test_booked", "=", True)]).filtered(
            lambda r: r._test_erwartet())
        if not repos:
            return False
        konto = self.env["biricon.backup.cloud.account"].sudo().search([("instance_uid", "!=", False)], limit=1)
        if not konto:
            return False
        try:
            konto._tests_abrufen(repos)
        except Exception:  # noqa: BLE001 - a slow or unreachable server must not stop the start of plans
            return False
        return True

    # -- status for the title bar

    def _fenster(self, modell, res_id, name):
        return {"type": "ir.actions.act_window", "name": name, "res_model": modell, "res_id": res_id,
                "views": [[False, "form"]], "target": "current"}

    def _titelleiste_eintrag(self):
        """One line of the status menu: {name, state, text, action}."""
        self.ensure_one()
        Run = self.env["biricon.backup.run"].sudo()
        repo = self.repository_id.sudo()
        lauf = Run.search([("plan_id", "=", self.id), ("state", "in", ("wartend", "laeuft"))],
                          order="id desc", limit=1)
        if lauf:
            daten = lauf.phase in DATEN_PHASEN
            text = _("Being transferred") if daten else _("Running")
            if lauf.progress:
                text += " (%d %%)" % lauf.progress
            return {"name": self.name, "state": "uebertragen" if daten else "laeuft", "text": text,
                    "action": self._fenster("biricon.backup.run", lauf.id, _("Run"))}
        letzter = self.last_run_id.sudo()
        if self.health in ("fehler", "ueberfaellig"):
            text = _("Overdue") if self.health == "ueberfaellig" else _("Failed")
            ziel = (self._fenster("biricon.backup.run", letzter.id, _("Run")) if letzter
                    else self._fenster("biricon.backup.plan", self.id, self.name))
            return {"name": self.name, "state": "fehler", "text": text, "action": ziel}
        if repo._test_erwartet():
            offen = self.env["biricon.backup.cloud.test"].sudo().search(
                [("repository_id", "=", repo.id), ("state", "in", TEST_OFFEN)], limit=1)
            ziel = (self._fenster("biricon.backup.cloud.test", offen.id, _("Restore Test")) if offen
                    else self._fenster("biricon.backup.repository", repo.id, repo.name))
            return {"name": self.name, "state": "test", "text": _("Being tested"), "action": ziel}
        test = repo.test_last_id
        if repo.test_booked and test and test.state in TEST_ROT:
            text = _("Restore test failed") if test.state == "fehlgeschlagen" else _("Restore test did not take place")
            return {"name": self.name, "state": "fehler", "text": text,
                    "action": self._fenster("biricon.backup.cloud.test", test.id, _("Restore Test"))}
        if self.health == "warnung":
            ziel = (self._fenster("biricon.backup.run", letzter.id, _("Run")) if letzter
                    else self._fenster("biricon.backup.plan", self.id, self.name))
            return {"name": self.name, "state": "warnung", "text": _("Done with warnings"), "action": ziel}
        if self.health == "ok":
            text = _("OK, tested") if (repo.test_booked and test and test.state == "bestanden") else _("OK")
            ziel = (self._fenster("biricon.backup.run", letzter.id, _("Run")) if letzter
                    else self._fenster("biricon.backup.plan", self.id, self.name))
            return {"name": self.name, "state": "ok", "text": text, "action": ziel}
        return None

    @api.model
    def backup_systray(self):
        """Status for the symbol in the title bar; ``False`` for users without access to backups
        and as long as no plan has run. Never raises."""
        try:
            if not self.env.user.has_group("biricon_backup.group_backup_user"):
                return False
            zeilen = [z for z in (p._titelleiste_eintrag() for p in self.sudo().search([("active", "=", True)]))
                      if z]
            if not zeilen:
                return False
            oben = max(zeilen, key=lambda z: RANG.get(z["state"], 0))
            # module updates: a line for administrators only, no extra request, never changes the symbol
            if self.env.user.has_group("base.group_system"):
                n = self.env["biricon.backup.modulupdate"].sudo().search_count(
                    [("status", "in", ("verfuegbar", "geladen", "bereit"))])
                if n:
                    zeilen = zeilen + [{
                        "name": _("Module updates"), "state": "ok", "text": _("%d available", n),
                        "action": self.env["ir.actions.act_window"]._for_xml_id("biricon_backup.action_modulupdate")}]
            return {"state": oben["state"], "text": oben["text"], "items": zeilen,
                    "dashboard": self.env["ir.actions.act_window"]._for_xml_id("biricon_backup.action_plan")}
        except Exception:  # noqa: BLE001 - a status symbol must never break the web client
            return False
