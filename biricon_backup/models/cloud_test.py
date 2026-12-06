# SPDX-License-Identifier: AGPL-3.0-or-later
"""Restore tests of the Biricon Cloud (protocol extension E11).

The tests themselves run on the provider's side, as a booked extra of the
Biricon Cloud.  This module only: shows the option when ordering, seals the
recovery key for the test runner and deposits or revokes it, and fetches
the series of tests with their reports.  It runs no such test itself and
offers none for other targets.
"""
import base64
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..lib import bb_crypto as C
from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from . import common

_logger = logging.getLogger(__name__)

AMPEL = [("ok", "Yes"), ("gelb", "Open / deviation"), ("rot", "No")]
FAEHIGKEIT = "wiederherstellungstest"


def _zeit(text):
    try:
        return fields.Datetime.to_datetime(text.replace("T", " ").rstrip("Z")) if text else False
    except (AttributeError, ValueError):
        return False


def dauer_text(sekunden):
    """Seconds as '7 min 12 s' / '1 h 03 min'."""
    s = int(sekunden or 0)
    if s <= 0:
        return ""
    if s < 60:
        return "%d s" % s
    if s < 3600:
        return "%d min %02d s" % (s // 60, s % 60)
    return "%d h %02d min" % (s // 3600, s % 3600 // 60)


class BackupCloudTest(models.Model):
    _name = "biricon.backup.cloud.test"
    _description = "Restore Test in the Biricon Cloud"
    _order = "created_on desc, id desc"
    _rec_name = "snapshot_uid"

    repository_id = fields.Many2one("biricon.backup.repository", required=True, ondelete="cascade", index=True)
    test_uid = fields.Char(string="Test ID", required=True, readonly=True, index=True)
    snapshot_uid = fields.Char(string="Snapshot", readonly=True)
    stand = fields.Datetime(string="State of", readonly=True)
    created_on = fields.Datetime(string="Scheduled", readonly=True)
    state = fields.Selection([("geplant", "Scheduled"), ("laeuft", "Running"), ("bestanden", "Passed"),
                              ("fehlgeschlagen", "Failed"), ("ausgefallen", "Did not take place")],
                             readonly=True)
    reason = fields.Char(readonly=True)
    test_start = fields.Datetime(string="Test Started", readonly=True)
    test_end = fields.Datetime(string="Test Finished", readonly=True)
    restore_s = fields.Integer(string="Restore Time (s)", readonly=True)
    duration_s = fields.Integer(string="Total Duration (s)", readonly=True)
    restore_display = fields.Char(
        string="Restore Time", compute="_compute_dauer",
        help="From the start of downloading and restoring until Odoo answered on the login page - the "
             "time after which work could go on in an emergency. Measured in the test environment of "
             "the provider; other hardware differs.")
    duration_display = fields.Char(string="Total Duration", compute="_compute_dauer")
    works_state = fields.Selection(AMPEL, string="Backup Worked", readonly=True)
    works_text = fields.Char(string="Backup Worked: Evidence", readonly=True)
    tested_state = fields.Selection(AMPEL, string="Backup Was Tested", readonly=True)
    tested_text = fields.Char(string="Backup Was Tested: Evidence", readonly=True)
    current_state = fields.Selection(AMPEL, string="Backup Is Current", readonly=True)
    current_text = fields.Char(string="Backup Is Current: Evidence", readonly=True)
    checks = fields.Text(readonly=True)
    photos = fields.Integer(string="Screenshots", readonly=True)
    proof_state = fields.Selection(
        [("gueltig", "Signature of the server valid"), ("ungueltig", "Signature INVALID"),
         ("pdf_abweichend", "Report differs from the signed checksum"), ("keiner", "No proof")],
        string="Proof", readonly=True, default="keiner")
    # the report holds screenshots with business data: only for people who manage backups
    pdf = fields.Binary(string="Report (PDF)", attachment=True, readonly=True,
                        groups="biricon_backup.group_backup_manager")
    pdf_name = fields.Char(readonly=True)
    pdf_sha256 = fields.Char(readonly=True)
    report_deleted = fields.Datetime(string="Report Deleted by the Provider", readonly=True)

    _test_uid_uniq = models.Constraint("unique (test_uid)", "The test ID must be unique.")

    @api.depends("restore_s", "duration_s")
    def _compute_dauer(self):
        for r in self:
            r.restore_display = dauer_text(r.restore_s)
            r.duration_display = dauer_text(r.duration_s)

    @api.model
    def _werte(self, t):
        def ampel(d):
            d = d if isinstance(d, dict) else {}
            return (d.get("status") if d.get("status") in ("ok", "gelb", "rot") else False,
                    (d.get("beleg") or "")[:500] or False)
        w, wt = ampel(t.get("funktioniert"))
        g, gt = ampel(t.get("getestet"))
        a, at = ampel(t.get("aktuell"))
        zustaende = dict(self._fields["state"].selection)
        zeilen = []
        for p in t.get("pruefungen") or []:
            if isinstance(p, dict):
                zeilen.append("%s %s%s%s" % (
                    "OK    " if p.get("ok") else "FAILED", p.get("code") or "?",
                    ": %s" % p["wert"] if p.get("wert") not in (None, "") else "",
                    " (expected %s)" % p["soll"] if p.get("soll") not in (None, "") else ""))
        return {
            "snapshot_uid": t.get("snapshot") or False, "stand": _zeit(t.get("stand")),
            "created_on": _zeit(t.get("angelegt")),
            "state": t.get("status") if t.get("status") in zustaende else False,
            "reason": t.get("grund") or False,
            "test_start": _zeit(t.get("test_start") or t.get("beginn")),
            "test_end": _zeit(t.get("test_ende") or t.get("ende")),
            "restore_s": int(t.get("wiederherstellung_s") or 0), "duration_s": int(t.get("dauer_s") or 0),
            "works_state": w, "works_text": wt, "tested_state": g, "tested_text": gt,
            "current_state": a, "current_text": at, "checks": "\n".join(zeilen) or False,
            "photos": int(t.get("fotos") or 0), "report_deleted": _zeit(t.get("bericht_geloescht")),
            "pdf_sha256": (t.get("pdf") or {}).get("sha256") or False,
        }


class BackupRepositoryCloudTest(models.Model):
    _inherit = "biricon.backup.repository"

    test_booked = fields.Boolean(string="Restore Test Booked", readonly=True, copy=False)
    test_rhythm = fields.Selection([("jedes_backup", "After every backup"), ("taeglich", "Daily"),
                                    ("woechentlich", "Weekly")], string="Test Rhythm", readonly=True, copy=False)
    test_key_state = fields.Selection(
        [("gueltig", "Deposited"), ("ungueltig", "Invalid - deposit again"), ("fehlt", "Not deposited")],
        string="Key for the Test Environment", readonly=True, copy=False, default="fehlt")
    test_key_on = fields.Datetime(string="Key Deposited On", readonly=True, copy=False)
    test_ids = fields.One2many("biricon.backup.cloud.test", "repository_id", string="Restore Tests",
                               groups="biricon_backup.group_backup_manager")
    test_last_id = fields.Many2one("biricon.backup.cloud.test", string="Latest Restore Test", readonly=True,
                                   copy=False, ondelete="set null")
    test_last_state = fields.Selection(related="test_last_id.state", string="Latest Test")
    test_snapshot = fields.Char(related="test_last_id.snapshot_uid", string="Tested Snapshot")
    test_works_state = fields.Selection(related="test_last_id.works_state")
    test_works_text = fields.Char(related="test_last_id.works_text")
    test_tested_state = fields.Selection(related="test_last_id.tested_state")
    test_tested_text = fields.Char(related="test_last_id.tested_text")
    test_current_state = fields.Selection(related="test_last_id.current_state")
    test_current_text = fields.Char(related="test_last_id.current_text")
    test_start = fields.Datetime(related="test_last_id.test_start")
    test_end = fields.Datetime(related="test_last_id.test_end")
    test_restore_display = fields.Char(related="test_last_id.restore_display")
    test_duration_display = fields.Char(related="test_last_id.duration_display")
    test_proof_state = fields.Selection(related="test_last_id.proof_state")
    test_pdf = fields.Binary(related="test_last_id.pdf", string="Report of the Latest Test",
                             groups="biricon_backup.group_backup_manager")
    test_pdf_name = fields.Char(related="test_last_id.pdf_name")

    def action_test_key(self):
        self.ensure_one()
        return {"type": "ir.actions.act_window", "name": _("Deposit Key for the Restore Test"),
                "res_model": "biricon.backup.cloud.test.key.wizard", "view_mode": "form", "target": "new",
                "context": {"default_repository_id": self.id}}

    def action_test_key_revoke(self):
        """Withdraw the consent: the server deletes the sealed key at once."""
        self.ensure_one()
        if not self.env.is_system():
            raise UserError(_("Only administrators may manage the key for the restore test."))
        konto = self.env["biricon.backup.cloud.account"]._konto()
        konto._ruf(lambda c: c.testschluessel_widerrufen(self.repo_uid))
        self.write({"test_key_state": "fehlt", "test_key_on": False})
        return True

    def action_test_refresh(self):
        self.env["biricon.backup.cloud.account"]._konto()._tests_abrufen(self)
        return True

    def _test_uebernehmen(self, w):
        """What ``GET /instanz`` tells about the restore test of this repository."""
        self.ensure_one()
        w = w if isinstance(w, dict) else {}
        self.write({
            "test_booked": bool(w.get("gebucht")),
            "test_rhythm": w.get("rhythmus") if w.get("rhythmus") in dict(
                self._fields["test_rhythm"].selection) else False,
            "test_key_state": w.get("schluessel") if w.get("schluessel") in ("gueltig", "ungueltig", "fehlt")
            else "fehlt",
            "test_key_on": _zeit(w.get("hinterlegt_am"))})

    def _tests_uebernehmen(self, antwort, client, pdf_grenze=5):
        """Store the series of one repository; fetch missing reports (a few per
        call), check the proof of the server. Returns the tests that failed newly."""
        self.ensure_one()
        Test = self.env["biricon.backup.cloud.test"].sudo()
        schluessel = [antwort["server_schluessel"]] if isinstance(antwort.get("server_schluessel"), dict) else []
        schluessel += (client.info_daten or {}).get("server_schluessel") or []
        bekannt = {t.test_uid: t for t in Test.search([("repository_id", "=", self.id)])}
        neu_fehl = Test.browse()
        juengster = Test.browse()       # the series comes newest first
        geholt = 0
        for t in antwort.get("tests") or []:
            uid = str(t.get("test_id") or "")
            if not P.RE_UUID.match(uid):
                continue
            werte = Test._werte(t)
            satz = bekannt.get(uid)
            vorher = satz.state if satz else None
            if satz:
                satz.write(werte)
            else:
                satz = Test.create(dict(werte, repository_id=self.id, test_uid=uid))
            if satz.state == "fehlgeschlagen" and vorher != "fehlgeschlagen":
                neu_fehl |= satz
            if not juengster and satz.state in ("bestanden", "fehlgeschlagen", "ausgefallen"):
                juengster = satz
            nachweis = t.get("nachweis")
            pdf = None
            if werte["pdf_sha256"] and not satz.pdf_name and not satz.report_deleted and geholt < pdf_grenze:
                geholt += 1
                try:
                    pdf = client.test_pdf(uid)
                except P.BackupFehler as e:
                    _logger.info("biricon_backup: report of restore test %s not fetched: %s", uid, L.bereinigen(e))
            if nachweis:
                ergebnis = P.nachweis_pruefen(schluessel, nachweis, pdf)
                if (nachweis.get("daten") or {}).get("test_id") != uid:
                    ergebnis = "ungueltig"
                if pdf is not None or not satz.pdf_name or ergebnis == "ungueltig":
                    satz.proof_state = ergebnis
            if pdf is not None:
                import hashlib
                if hashlib.sha256(pdf).hexdigest() != werte["pdf_sha256"]:
                    satz.proof_state = "pdf_abweichend"
                satz.write({"pdf": base64.b64encode(pdf),
                            "pdf_name": "restore-test-%s.pdf" % (werte["snapshot_uid"] or uid)})
        fertig = juengster or self.test_last_id
        self.write({"test_booked": bool(antwort.get("gebucht")), "test_last_id": fertig.id,
                    "test_key_state": antwort.get("schluessel") if antwort.get("schluessel") in (
                        "gueltig", "ungueltig", "fehlt") else self.test_key_state})
        return neu_fehl


class BackupPlanCloudTest(models.Model):
    _inherit = "biricon.backup.plan"

    test_booked = fields.Boolean(related="repository_id.test_booked")
    test_works_state = fields.Selection(related="repository_id.test_works_state")
    test_works_text = fields.Char(related="repository_id.test_works_text")
    test_tested_state = fields.Selection(related="repository_id.test_tested_state")
    test_tested_text = fields.Char(related="repository_id.test_tested_text")
    test_current_state = fields.Selection(related="repository_id.test_current_state")
    test_current_text = fields.Char(related="repository_id.test_current_text")
    test_start = fields.Datetime(related="repository_id.test_start")
    test_end = fields.Datetime(related="repository_id.test_end")
    test_restore_display = fields.Char(related="repository_id.test_restore_display")
    test_duration_display = fields.Char(related="repository_id.test_duration_display")


class BackupCloudAccountTest(models.Model):
    _inherit = "biricon.backup.cloud.account"

    test_available = fields.Boolean(string="Restore Test Offered", readonly=True, copy=False)
    test_runner_pub = fields.Char(readonly=True, copy=False)
    test_runner_key_id = fields.Char(string="Key of the Test Environment", readonly=True, copy=False)
    test_consent_version = fields.Char(readonly=True, copy=False)

    def _test_uebernehmen(self, i):
        w = i.get("wiederherstellungstest")
        if not isinstance(w, dict):
            return
        rs = w.get("runner_schluessel") if isinstance(w.get("runner_schluessel"), dict) else {}
        self.write({"test_available": True,
                    "test_runner_pub": rs.get("pub") if rs.get("alg", "x25519") == "x25519" else False,
                    "test_runner_key_id": rs.get("key_id") or False,
                    "test_consent_version": w.get("einwilligung_version") or False})

    def _tests_abrufen(self, repos=None, client=None):
        """Fetch the series of tests of every repository with the option booked.
        A failed test raises the same internal alarm as a failed run."""
        self.ensure_one()
        Repo = self.env["biricon.backup.repository"].sudo()
        repos = repos if repos is not None else Repo.search([("test_booked", "=", True)])
        repos = repos.filtered(lambda r: r.destination_id.type == "cloud")
        if not repos or not self.instance_uid:
            return False
        sprache = "de" if (self.env.lang or self.env.user.lang or "").startswith("de") else "en"
        eigener = client is None
        client = client or self._client()
        try:
            if not client.faehig(FAEHIGKEIT):
                return False
            for repo in repos:
                try:
                    neu_fehl = repo._tests_uebernehmen(client.testreihe(repo.repo_uid, 50, sprache), client)
                except P.BackupFehler as e:
                    _logger.info("biricon_backup: restore tests of %s not read: %s", repo.repo_uid, L.bereinigen(e))
                    continue
                for test in neu_fehl[:1]:
                    for plan in self.env["biricon.backup.plan"].sudo().search(
                            [("repository_id", "=", repo.id), ("active", "=", True)]):
                        plan._alarm(_("Restore test in the Biricon Cloud failed"), _(
                            "The restore test of snapshot %(snap)s of plan '%(plan)s' in the Biricon Cloud "
                            "failed (%(reason)s). Read the report at the repository.",
                            snap=test.snapshot_uid or "?", plan=plan.name, reason=test.reason or "-"))
        finally:
            if eigener:
                client.schliessen()
        return True

    def _testschluessel_hinterlegen(self, repo, schluessel_text):
        """Seal the recovery key for the test runner and deposit the seal.
        The key leaves this instance only sealed and is never logged."""
        self.ensure_one()
        for versuch in (0, 1):
            if not self.test_runner_pub or versuch:
                self.action_sync()
            if not self.test_runner_pub:
                raise UserError(_("The Biricon Cloud has no test environment set up yet. Try again later."))
            siegel = C.testschluessel_versiegeln(schluessel_text, P.b64u_dec(self.test_runner_pub), repo.repo_uid)
            client = self._client()
            try:
                r = client.testschluessel_hinterlegen(repo.repo_uid, siegel, self.test_consent_version or "")
                break
            except P.ServerFehler as e:
                if e.server_code == "runner_schluessel" and not versuch:
                    continue        # the key of the test environment changed: read it again, seal again
                raise UserError(self._fehlertext(e))
            except P.BackupFehler as e:
                raise UserError(_("The Biricon Cloud is not reachable right now: %s", L.bereinigen(e)))
            finally:
                client.schliessen()
        repo.sudo().write({"test_key_state": r.get("schluessel") if r.get("schluessel") in (
            "gueltig", "ungueltig", "fehlt") else "gueltig",
            "test_key_on": _zeit(r.get("hinterlegt_am")) or fields.Datetime.now()})
        return True
